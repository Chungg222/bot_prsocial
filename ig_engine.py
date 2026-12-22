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
            raise ValueError(f"Dòng {idx}: username Instagram không hợp lệ ('{parts[0].strip()}').")

        raw_cookie = parts[1].strip()
        c_map = parse_cookie_header(raw_cookie)
        if not raw_cookie or "=" not in raw_cookie or not c_map:
            raise ValueError(f"Dòng {idx} (@{raw_user}): thiếu hoặc sai định dạng Cookie Instagram.")
        if not (c_map.get("sessionid") or c_map.get("csrftoken")):
            raise ValueError(f"Dòng {idx} (@{raw_user}): Cookie cần có sessionid hoặc csrftoken.")

        raw_proxy = parts[2].strip() if len(parts) >= 3 else ""
        norm_proxy = normalize_proxy_url(raw_proxy) if raw_proxy else ""

        items[raw_user] = {
            "username": raw_user,
            "cookie": raw_cookie,
            "proxy": norm_proxy,
        }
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
        self.session = self._create_session()

    def _create_session(self) -> Any:
        sess = http_lib.Session(impersonate="chrome") if USING_CURL_CFFI else http_lib.Session()
        if self.proxy:
            try:
                sess.proxies = {"http": self.proxy, "https": self.proxy}
            except Exception:
                pass
        return sess

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._session_tokens = {}
        self._session_tokens_ts = 0.0
        self._uid_cache.clear()

    def set_proxy(self, proxy: str) -> None:
        new_p = (proxy or "").strip()
        if new_p != self.proxy:
            self.proxy = new_p
            self.close()
            self.session = self._create_session()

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

    def verify_auth(self) -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình Cookie Instagram (cần sessionid / csrftoken)."}
        c = parse_cookie_header(self.cookie)
        if not c.get("sessionid"):
            return {"ok": False, "auth_expired": True, "detail": "Thiếu sessionid trong Cookie Instagram."}
        try:
            resp = self.session.get(
                f"{IG_BASE}/accounts/edit/",
                headers=self._base_headers(referer=f"{IG_BASE}/", mode="html"),
                timeout=min(self.timeout, 15),
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
            final_url = str(getattr(resp, "url", "") or "")
            if "/accounts/login" in final_url or "/challenge" in final_url:
                return {"ok": False, "auth_expired": True, "detail": "Cookie Instagram đã hết hạn hoặc bị checkpoint."}
            if resp.status_code == 200:
                uid = self.get_logged_in_uid() or "-"
                return {"ok": True, "detail": f"Cookie hợp lệ (ds_user_id: {uid})."}
            if resp.status_code == 429:
                return {"ok": False, "rate_limited": True, "detail": "Instagram đang giới hạn tốc độ (429)."}
            return {"ok": False, "detail": f"Instagram trả HTTP {resp.status_code}."}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối Instagram: {exc}"}

    def _absorb_response_cookies(self, resp: Any) -> None:
        if not self.cookie:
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
            updates = {str(k): str(v) for k, v in rc.items() if k and v}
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
            "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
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

        cookies = parse_cookie_header(self.cookie)
        csrftoken = cookies.get("csrftoken", "")
        ds_user_id = cookies.get("ds_user_id", "")

        try:
            resp = self.session.get(
                profile_url,
                headers=self._base_headers(referer=f"{IG_BASE}/", mode="html"),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối Instagram: {exc}"}

        if resp.status_code == 404:
            return {"ok": False, "not_found": True, "error": f"Tài khoản IG @{username} không tồn tại (404)."}
        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ (429)."}
        if resp.status_code in (401, 403):
            self._session_tokens = {}
            return {"ok": False, "auth_expired": True, "error": f"Cookie Instagram bị từ chối (HTTP {resp.status_code})."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"Instagram trả HTTP {resp.status_code} khi mở @{username}."}

        final_url = str(getattr(resp, "url", "") or profile_url)
        if "/accounts/login" in final_url or "/challenge" in final_url:
            self._session_tokens = {}
            return {"ok": False, "auth_expired": True, "error": "Cookie Instagram hết hạn hoặc bị checkpoint."}

        html_txt = resp.text or ""

        def find_pat(pat: str, default: str = "") -> str:
            m = re.search(pat, html_txt)
            return m.group(1) if m else default

        fb_dtsg = find_pat(r'\["DTSGInitialData",\[\],\{"token":"([^"]+)"') or find_pat(r'"dtsg":\{"token":"([^"]+)"')
        lsd = find_pat(r'\["LSD",\[\],\{"token":"([^"]+)"', "gqT7CsO0GQv0OewJfbPtgv")
        html_csrf = find_pat(r'"csrf_token":"([^"]+)"')
        if html_csrf:
            csrftoken = html_csrf

        actor_id = find_pat(r'"actorID":"(\d+)"') or find_pat(r'"NON_FACEBOOK_USER_ID":"(\d+)"') or ds_user_id or "0"
        spin_r = find_pat(r'"__spin_r":(\d+)', "1058357123")
        spin_b = find_pat(r'"__spin_b":"([^"]+)"', "trunk")
        spin_t = find_pat(r'"__spin_t":(\d+)', str(int(time.time())))
        hsi = find_pat(r'"hsi":"([^"]+)"', "7717733061462376731")
        hs = find_pat(r'"haste_session":"([^"]+)"', "20797.HYP:instagram_web_pkg.2.1...0")
        jazoest = find_pat(r"jazoest=(\d+)") or self._compute_jazoest(fb_dtsg or csrftoken)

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
                return {"ok": False, "not_found": True, "error": f"Tài khoản IG @{username} không tồn tại hoặc đã bị khóa."}
            return {"ok": False, "error": f"Không lấy được user_id của @{username}."}
        self._uid_cache[username.lower()] = target_user_id

        if not fb_dtsg:
            return {"ok": False, "auth_expired": True, "error": "Không tìm thấy fb_dtsg (Cookie IG có thể đã hết hạn)."}

        base_tokens = {
            "ok": True,
            "fb_dtsg": fb_dtsg,
            "lsd": lsd,
            "csrftoken": csrftoken,
            "actor_id": actor_id,
            "spin_r": spin_r,
            "spin_b": spin_b,
            "spin_t": spin_t,
            "hsi": hsi,
            "hs": hs,
            "jazoest": jazoest,
        }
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

        for attempt in range(2):
            used_cache = bool(self._session_tokens and attempt == 0)
            ctx = self._extract_profile_context(clean_user, force_refresh=(attempt == 1))
            if not ctx.get("ok"):
                return ctx

            self._req_counter += 1
            variables = json.dumps(
                {
                    "target_user_id": str(ctx["target_user_id"]),
                    "container_module": "profile",
                    "nav_chain": "PolarisProfilePostsTabRoot:profilePage:1:via_cold_start",
                },
                separators=(",", ":"),
            )
            form_data = {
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
                "__crn": "comet.igweb.PolarisProfilePostsTabRoute",
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": "usePolarisFollowMutation",
                "server_timestamps": "true",
                "variables": variables,
                "doc_id": IG_FOLLOW_DOC_ID,
            }
            headers = self._base_headers(referer=ctx["profile_url"], mode="graphql")
            headers["x-csrftoken"] = ctx["csrftoken"]
            headers["x-fb-lsd"] = ctx["lsd"]

            try:
                resp = self.session.post(f"{IG_BASE}/api/graphql", headers=headers, data=form_data, timeout=self.timeout)
                self._absorb_response_cookies(resp)
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi gửi Follow IG: {exc}"}

            if resp.status_code == 429:
                return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ Follow (429)."}
            if resp.status_code in (400, 401, 403) and used_cache and attempt == 0:
                self._session_tokens = {}
                continue
            if resp.status_code != 200:
                self._session_tokens = {}
                return {
                    "ok": False,
                    "auth_expired": resp.status_code in (401, 403),
                    "error": f"Instagram GraphQL trả HTTP {resp.status_code}",
                }

            raw_txt = resp.text or ""
            if raw_txt.startswith("for (;;);"):
                raw_txt = raw_txt[len("for (;;);"):]
            try:
                res_json = json.loads(raw_txt)
            except Exception:
                return {"ok": False, "error": "Phản hồi Follow IG không phải JSON hợp lệ."}

            if res_json.get("errors"):
                err_msg = str(res_json["errors"][0].get("message") or "GraphQL error")
                err_low = err_msg.lower()
                if used_cache and attempt == 0 and any(k in err_low for k in ("token", "csrf", "dtsg", "lsd", "stale")):
                    self._session_tokens = {}
                    continue
                return {
                    "ok": False,
                    "auth_expired": any(k in err_low for k in ("login_required", "checkpoint", "not logged in")),
                    "rate_limited": any(k in err_low for k in ("feedback_required", "rate limit", "try again later", "please wait")),
                    "error": f"Instagram từ chối Follow: {err_msg}",
                }

            node = (res_json.get("data") or {}).get("xdt_create_friendship") or {}
            fst = node.get("friendship_status") or {}
            if fst.get("following") or fst.get("outgoing_request"):
                return {"ok": True, "action": "follow", "target": node.get("username") or clean_user}
            return {"ok": False, "error": "Instagram không xác nhận trạng thái following=true."}

        return {"ok": False, "error": f"Không thể Follow @{clean_user}."}

    def _resolve_media_id_from_page(self, post_url: str) -> Tuple[str, str]:
        try:
            resp = self.session.get(
                post_url,
                headers=self._base_headers(referer=f"{IG_BASE}/", mode="html"),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
            if resp.status_code == 404:
                return "", "NOT_FOUND"
            final_url = str(getattr(resp, "url", "") or post_url)
            if "/accounts/login" in final_url or "/challenge" in final_url:
                return "", "AUTH_EXPIRED"
            html_txt = resp.text or ""
            low_html = html_txt.lower()
            if any(marker in low_html for marker in (
                "sorry, this page isn't available",
                "the link you followed may be broken",
                "trang này hiện không khả dụng",
            )):
                return "", "NOT_FOUND"
            m_csrf = re.search(r'"csrf_token":"([^"]+)"', html_txt)
            if m_csrf:
                self.cookie = merge_cookie_headers(self.cookie, {"csrftoken": m_csrf.group(1)})
            for pat in (
                r'"media_id":"(\d+)"',
                r'instagram://media\?id=(\d+)',
                r'"props":\{"media_id":"(\d+)"',
                r'"id":"(\d{15,22})_\d+"',
                r'"pk":"(\d{15,22})"',
            ):
                m = re.search(pat, html_txt)
                if m:
                    return m.group(1), ""
            sc = extract_instagram_shortcode(final_url)
            if sc and len(sc) <= 14:
                mid = shortcode_to_media_id(sc)
                if mid:
                    return mid, ""
        except Exception as exc:
            return "", f"Lỗi mở bài viết IG: {exc}"
        return "", "Không trích xuất được media_id của bài viết Instagram."

    def like_post(self, post_url: str) -> Dict[str, Any]:
        """Thả tim (Like) bài viết/Reel Instagram qua POST /api/v1/web/likes/{media_id}/like/."""
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Thiếu Cookie Instagram."}

        url = (post_url or "").strip()
        if not url.startswith("http"):
            url = f"{IG_BASE}/p/{url.strip('/')}/"

        shortcode = extract_instagram_shortcode(url)
        media_id = shortcode_to_media_id(shortcode) if (shortcode and len(shortcode) <= 14) else ""
        resolved_from_page = False
        page_exists_200 = False
        if not media_id:
            media_id, err = self._resolve_media_id_from_page(url)
            resolved_from_page = True
            if err == "NOT_FOUND":
                return {"ok": False, "not_found": True, "error": "Bài viết Instagram không tồn tại (404)."}
            if err == "AUTH_EXPIRED":
                return {"ok": False, "auth_expired": True, "error": "Cookie Instagram hết hạn hoặc bị checkpoint."}
            if not media_id:
                return {"ok": False, "error": err or f"Không tách được media_id từ '{url}'."}
            page_exists_200 = True

        # Đảm bảo có csrftoken trước khi POST
        if not parse_cookie_header(self.cookie).get("csrftoken"):
            resolved_id, err = self._resolve_media_id_from_page(url)
            resolved_from_page = True
            if err == "NOT_FOUND":
                return {"ok": False, "not_found": True, "error": "Bài viết Instagram không tồn tại (404)."}
            if err == "AUTH_EXPIRED":
                return {"ok": False, "auth_expired": True, "error": "Cookie Instagram hết hạn."}
            if resolved_id:
                page_exists_200 = True

        resp = None
        for attempt in range(2):
            headers = self._base_headers(referer=url, mode="web_api")
            try:
                resp = self.session.post(
                    f"{IG_BASE}/api/v1/web/likes/{media_id}/like/",
                    headers=headers,
                    data="",
                    timeout=self.timeout,
                )
                self._absorb_response_cookies(resp)
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi gửi Like IG: {exc}"}

            if attempt == 0 and (resp.status_code in (400, 403) or (resp.status_code == 404 and not resolved_from_page)):
                resolved_id, err = self._resolve_media_id_from_page(url)
                resolved_from_page = True
                if err == "NOT_FOUND":
                    return {"ok": False, "not_found": True, "error": "Bài viết Instagram không tồn tại (404)."}
                if err == "AUTH_EXPIRED":
                    return {"ok": False, "auth_expired": True, "error": "Cookie Instagram hết hạn hoặc bị checkpoint."}
                if resolved_id:
                    page_exists_200 = True
                    media_id = resolved_id
                continue
            break

        if resp.status_code == 404:
            if not page_exists_200:
                return {"ok": False, "not_found": True, "error": "Bài viết Instagram không tồn tại (404)."}
            return {"ok": False, "error": f"Instagram Like API trả 404 dù trang bài viết tồn tại (media_id={media_id})."}
        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ Like (429)."}
        if resp.status_code in (401, 403):
            return {"ok": False, "auth_expired": True, "error": f"Cookie IG hết hạn/từ chối (HTTP {resp.status_code})."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"Instagram Like trả HTTP {resp.status_code}: {(resp.text or '')[:160]}"}

        try:
            j = resp.json()
        except Exception:
            return {"ok": False, "error": "Phản hồi Like IG không phải JSON hợp lệ."}

        if j.get("status") == "ok":
            return {"ok": True, "action": "like", "target": shortcode or media_id, "media_id": media_id}

        msg = str(j.get("message") or j.get("feedback_message") or "Like thất bại")
        low = msg.lower()
        return {
            "ok": False,
            "auth_expired": any(k in low for k in ("login_required", "checkpoint", "not logged in")),
            "rate_limited": any(k in low for k in ("feedback_required", "rate", "try again later", "wait")),
            "error": f"Instagram từ chối Like: {msg}",
        }

    def execute_action(self, action: str, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        act = (action or "").strip().lower()
        if act == "follow":
            return self.follow_target(target_url, fallback_target)
        if act in {"like", "tym"}:
            return self.like_post(target_url or fallback_target)
        return {"ok": False, "error": f"Chưa hỗ trợ tự động hành động IG '{act}'."}