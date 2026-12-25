#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PR.SOCIAL — Web Cabinet CMD / Terminal Dashboard (v16.0 Pro)
Nâng cấp từ backup_v15.py — Tăng độ bền LinkedIn (VN), chờ 3s khi hết task, bỏ IG thủ công.

Các điểm nâng cấp chính ở v16.0 Pro:
  + LinkedIn: retry điều hướng mặc định 10 lần (config li_nav_retries / --li-nav-retries), backoff tăng dần.
  + Queue: khi tạm hết nhiệm vụ khả dụng thì chờ 3s rồi quét lại (không dừng vòng).
  + Instagram: chỉ chạy task IG có auto (follow); task IG khác bị hủy/bỏ qua, không làm thủ công.

Kế thừa từ v15.0 Pro:
  + Bổ sung nền tảng LinkedIn (li / in / ln) vào PLATFORM_CATALOG (20 nền tảng).
  + Trích xuất Cookie LinkedIn trực tiếp từ file HAR (extract_li_cookie_from_har).
  + Kiến trúc LinkedInWebClient (Hybrid Voyager HTTP + Camoufox + Auto-Screenshot):
      - Xác thực phiên qua /voyager/api/me (kiểm tra li_at & JSESSIONID) hoặc /feed/.
      - Tắt HTTP/3 & IPv6 trong firefox_user_prefs + ignore_https_errors + retry 3 lớp
        chống lỗi NS_ERROR_NET_RESET khi điều hướng trên Camoufox.
      - Hỗ trợ Follow cả trang công ty (/company/, /showcase/), trường học (/school/)
        và hồ sơ cá nhân (/in/, gồm cả fallback mở menu More/Xem thêm -> Follow).
      - Khóa chặt selector vào top-card chính, loại trừ sidebar gợi ý & feed posts.
      - Bắt response POST /voyager/api/feed/dash/followingStates/... (HTTP 200/201)
        hoặc xác nhận nút chuyển trạng thái Following/Đang theo dõi.
      - Tự động chụp ảnh minh chứng (.png) và tự động nộp lên /api/tasks/{id}/submit
        (tôn trọng submit_after_sec, ghi nhận pending_review & pending_usd).
  + Sửa lỗi hàng đợi claim_next_valid_task:
      - Luôn tải từ trang 1 (next_page_to_fetch = 1) khi chuyển sang truy vấn theo nền tảng
        (khắc phục lỗi bỏ sót nhiệm vụ trang 1 sau khi lọc chỉ tiêu riêng như li=5).
      - Chỉ ghép tự động ảnh đối với hành động hỗ trợ (linkedin:follow), không nhận nhầm connect.
  + Quản trị & CLI mở rộng:
      - Phím tắt [L]: Cấu hình LinkedIn Cookie / .har, Headless, Auto-Screenshot.
      - Tích hợp vào [H] Health Check, [S] Cài đặt nâng cao, Tab [3] badge [AUTO-LI+SHOT].
      - Thêm cờ CLI: --li-cookie, --li-har, --li-show-browser, --li-no-auto-shot, --li-keep-shots.
"""

import argparse
import atexit
import csv
import ctypes
import html as html_lib
import json
import os
import random
import re
import shutil
import sys
import time
import unicodedata
import urllib.parse
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

VERSION = "16.0 Pro"
IG_AUTO_ACTIONS = {"follow"}  # v16: batch Instagram chỉ auto follow; task khác bỏ qua (không làm thủ công)

try:
    from curl_cffi import requests as http_lib
    USING_CURL_CFFI = True
except ImportError:
    USING_CURL_CFFI = False
    try:
        import requests as http_lib
    except ImportError:
        print("[!] Thiếu thư viện HTTP. Hãy chạy: pip install requests (hoặc pip install curl_cffi)")
        sys.exit(1)

try:
    from camoufox.sync_api import Camoufox
    USING_CAMOUFOX = True
except ImportError:
    Camoufox = None
    USING_CAMOUFOX = False

WEB_BASE = "https://pr.social"

IG_BASE = "https://www.instagram.com"
IG_APP_ID = "936619743392459"
IG_ASBD_ID = "359341"
IG_FOLLOW_DOC_ID = "26508036048874888"

X_BASE = "https://x.com"
X_BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

GH_BASE = "https://github.com"
GH_API_BASE = "https://api.github.com"

TT_BASE = "https://www.tiktok.com"
LI_BASE = "https://www.linkedin.com"

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_FILE = BASE_DIR / "prsocial_web_config.json"
LEGACY_CONFIG_FILE = BASE_DIR / "prsocial_config.json"
SESSION_LOG_FILE = BASE_DIR / "prsocial_session_history.jsonl"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CAB_DATA_RE = re.compile(
    r'<script[^>]+id=["\']cab-data["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

# ============================================================================
# DANH MỤC 20 NỀN TẢNG KHẢ DỤNG TRÊN PR.SOCIAL & ALIAS CHUẨN HÓA
# ============================================================================

PLATFORM_CATALOG: List[Dict[str, Any]] = [
    {"key": "instagram", "name": "Instagram", "aliases": ("ig", "insta", "instagram"), "auto": True},
    {"key": "twitter", "name": "X (Twitter)", "aliases": ("x", "tw", "twitter", "x (twitter)"), "auto": True},
    {"key": "github", "name": "GitHub", "aliases": ("gh", "git", "github"), "auto": True},
    {"key": "discord", "name": "Discord", "aliases": ("dc", "dis", "discord"), "auto": False},
    {"key": "telegram", "name": "Telegram", "aliases": ("tg", "tele", "telegram"), "auto": False},
    {"key": "tiktok", "name": "TikTok", "aliases": ("tt", "tik", "tiktok"), "auto": True},
    {"key": "linkedin", "name": "LinkedIn", "aliases": ("li", "in", "ln", "linkedin"), "auto": True},
    {"key": "ok", "name": "OK", "aliases": ("ok", "odnoklassniki"), "auto": False},
    {"key": "dzen", "name": "Dzen", "aliases": ("dzen", "zen"), "auto": False},
    {"key": "kick", "name": "Kick", "aliases": ("kick",), "auto": False},
    {"key": "kwai", "name": "Kwai", "aliases": ("kwai",), "auto": False},
    {"key": "lemon8", "name": "Lemon8", "aliases": ("lemon8", "l8"), "auto": False},
    {"key": "likee", "name": "Likee", "aliases": ("likee",), "auto": False},
    {"key": "mastodon", "name": "Mastodon", "aliases": ("mastodon", "masto"), "auto": False},
    {"key": "max", "name": "MAX", "aliases": ("max",), "auto": False},
    {"key": "snapchat", "name": "Snapchat", "aliases": ("snapchat", "snap"), "auto": False},
    {"key": "vk", "name": "VK", "aliases": ("vk", "vkontakte"), "auto": False},
    {"key": "bluesky", "name": "Bluesky", "aliases": ("bluesky", "bsky"), "auto": False},
    {"key": "bilibili", "name": "Bilibili", "aliases": ("bilibili", "bili"), "auto": False},
    {"key": "clapper", "name": "Clapper", "aliases": ("clapper",), "auto": False},
]

PLATFORM_META_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in PLATFORM_CATALOG}
PLATFORM_ALIAS_MAP: Dict[str, str] = {}
for _item in PLATFORM_CATALOG:
    PLATFORM_ALIAS_MAP[_item["key"]] = _item["key"]
    PLATFORM_ALIAS_MAP[_item["name"].lower()] = _item["key"]
    for _al in _item["aliases"]:
        PLATFORM_ALIAS_MAP[_al.lower()] = _item["key"]

PLATFORM_SHORT_BADGE: Dict[str, str] = {
    "instagram": "IG",
    "twitter": "X",
    "github": "GH",
    "tiktok": "TT",
    "linkedin": "LI",
    "telegram": "TG",
    "discord": "DC",
    "youtube": "YT",
    "facebook": "FB",
    "bluesky": "BSKY",
    "mastodon": "MASTO",
    "bilibili": "BILI",
    "snapchat": "SNAP",
}


def canonical_platform(raw: str) -> str:
    """Chuẩn hóa mọi tên/viết tắt nền tảng (VD: ig -> instagram, x -> twitter, li -> linkedin)."""
    s = (raw or "").strip().lower()
    if not s:
        return ""
    return PLATFORM_ALIAS_MAP.get(s, s)


def platform_display_name(plat_key: str) -> str:
    k = canonical_platform(plat_key)
    meta = PLATFORM_META_MAP.get(k)
    return meta["name"] if meta else (plat_key or "-")


def platform_short_name(plat_key: str) -> str:
    k = canonical_platform(plat_key)
    return PLATFORM_SHORT_BADGE.get(k, k.upper() or "?")


# ============================================================================
# HỖ TRỢ HIỂN THỊ MÀU, ĐỘ RỘNG UNICODE & UTF-8 CHUẨN TRÊN WINDOWS CMD
# ============================================================================

def init_windows_console() -> bool:
    """Bật UTF-8 và ANSI Virtual Terminal Processing trên Windows cmd.exe."""
    if os.name == "nt":
        try:
            os.system("chcp 65001 >nul 2>&1")
        except Exception:
            pass
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    return True


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"
    BG_DARK = "\033[48;5;235m"
    BG_ACCENT = "\033[48;5;202m"


ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def char_display_width(ch: str) -> int:
    """Tính độ rộng hiển thị trên terminal cho ký tự Unicode/CJK/Emoji/Combining."""
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Cf", "Mn", "Me"):
        return 0
    eaw = unicodedata.east_asian_width(ch)
    if eaw in ("W", "F"):
        return 2
    cp = ord(ch)
    if 0x1F300 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF:
        return 2
    return 1


def visible_len(text: str) -> int:
    plain = strip_ansi(text)
    return sum(char_display_width(ch) for ch in plain)


def pad_right(text: str, width: int) -> str:
    """Cắt/đệm chuỗi có mã ANSI theo đúng độ rộng hiển thị terminal."""
    if width <= 0:
        return ""
    vlen = visible_len(text)
    if vlen == width:
        return text
    if vlen < width:
        return text + (" " * (width - vlen))
    if width <= 3:
        return "." * width

    out: List[str] = []
    vis = 0
    target = width - 3
    i = 0
    has_ansi = False
    while i < len(text):
        if text[i] == "\033":
            m = ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        cw = char_display_width(text[i])
        if vis + cw <= target:
            out.append(text[i])
            vis += cw
            i += 1
        else:
            break
    gap = max(0, target - vis)
    suffix = f"{' ' * gap}...{C.RESET}" if has_ansi else f"{' ' * gap}..."
    out.append(suffix)
    return "".join(out)


def truncate_plain(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if visible_len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    out: List[str] = []
    vis = 0
    target = max_len - 3
    for ch in text:
        cw = char_display_width(ch)
        if vis + cw <= target:
            out.append(ch)
            vis += cw
        else:
            break
    return "".join(out) + "..."


def clear_screen() -> None:
    if os.name == "nt":
        os.system("cls")
    else:
        os.system("clear")


def get_term_width(default: int = 108) -> int:
    cols = shutil.get_terminal_size((default, 30)).columns
    return max(84, min(cols, 136))


def ring_bell(enabled: bool) -> None:
    if enabled:
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass


# ============================================================================
# TIỆN ÍCH DỮ LIỆU, PROXY, CẤU HÌNH NGUYÊN TỬ & NHẬT KÝ PHIÊN
# ============================================================================

def parse_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if val is None or val == "":
        return default
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on", "bat", "bật"):
        return True
    if s in ("0", "false", "no", "n", "off", "tat", "tắt"):
        return False
    return default


def safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def safe_str(val: Any, default: str = "-") -> str:
    if val is None or val == "":
        return default
    return str(val)


def fmt_money(val: Any) -> str:
    return f"${safe_float(val):.4f}"


def fmt_units_to_usd(units_or_usd: Any) -> str:
    val = safe_float(units_or_usd)
    if isinstance(units_or_usd, int) or (val >= 1.0 and float(int(val)) == val):
        return f"${val / 10000.0:.4f}"
    return f"${val:.4f}"


def fmt_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}p{rem_s:02d}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}g{rem_m:02d}p"


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return "(Chưa nhập)"
    if len(s) <= 16:
        return s[:4] + "***"
    return f"{s[:10]}...{s[-6:]}"


def parse_proxy_for_requests(proxy_url: str) -> Optional[Dict[str, str]]:
    p = (proxy_url or "").strip()
    if not p:
        return None
    if "://" not in p:
        p = "http://" + p
    return {"http": p, "https": p}


def parse_proxy_for_playwright(proxy_url: str) -> Optional[Dict[str, str]]:
    p = (proxy_url or "").strip()
    if not p:
        return None
    if "://" not in p:
        p = "http://" + p
    parsed = urllib.parse.urlparse(p)
    if not parsed.hostname:
        return None
    scheme = parsed.scheme or "http"
    port = f":{parsed.port}" if parsed.port else ""
    out: Dict[str, str] = {"server": f"{scheme}://{parsed.hostname}{port}"}
    if parsed.username:
        out["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        out["password"] = urllib.parse.unquote(parsed.password)
    return out


def mask_proxy_url(proxy_url: str) -> str:
    p = (proxy_url or "").strip()
    if not p:
        return "(Tắt)"
    if "://" not in p:
        p = "http://" + p
    try:
        parsed = urllib.parse.urlparse(p)
        port = f":{parsed.port}" if parsed.port else ""
        if parsed.username:
            return f"{parsed.scheme}://***@{parsed.hostname}{port}"
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    except Exception:
        return mask_secret(p)


def host_matches_domain(url: str, domains: Tuple[str, ...]) -> bool:
    """Kiểm tra chính xác hostname thuộc domain chỉ định (tránh khớp nhầm query string)."""
    raw = (url or "").strip()
    if not raw:
        return False
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    try:
        host = (urllib.parse.urlparse(raw).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False
    for d in domains:
        dl = d.lower().lstrip(".").rstrip(".")
        if host == dl or host.endswith("." + dl):
            return True
    return False


def parse_cookie_header(cookie_str: str) -> Dict[str, str]:
    cookies: Dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            ck = k.strip()
            cv = v.strip()
            if ck and cv:
                cookies[ck] = cv
    return cookies


def merge_cookie_headers(base_cookie: str, new_pairs: Dict[str, str]) -> str:
    merged = parse_cookie_header(base_cookie)
    for k, v in new_pairs.items():
        if k and v is not None and str(v).strip() and str(v).strip().lower() != "deleted":
            merged[k.strip()] = str(v).strip()
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def _is_expired_set_cookie(header_val: str, cookie_val: str) -> bool:
    v_low = (cookie_val or "").strip().strip('"').lower()
    if not v_low or v_low == "deleted":
        return True
    h_low = (header_val or "").lower()
    m_max = re.search(r"max-age\s*=\s*(-?\d+)", h_low)
    if m_max and safe_int(m_max.group(1), 1) <= 0:
        return True
    if "01 jan 1970" in h_low or "01-jan-1970" in h_low or "1970 00:00:00" in h_low:
        return True
    return False


def extract_domain_cookie_from_har(har_path: str, domains: Tuple[str, ...]) -> str:
    """
    Trích xuất chuỗi Cookie của các domain chỉ định từ file HAR.
    - Khớp chính xác hostname (không khớp nhầm query string).
    - Đọc cả Request Cookie lẫn Response Set-Cookie, tự loại bỏ cookie bị xóa/hết hạn.
    """
    p = Path(har_path)
    if not p.exists():
        return ""
    try:
        har = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return ""

    cookie_map: Dict[str, str] = {}
    for entry in har.get("log", {}).get("entries", []):
        req = entry.get("request") or {}
        res = entry.get("response") or {}
        url = safe_str(req.get("url"), "")
        if not host_matches_domain(url, domains):
            continue

        for c in req.get("cookies") or []:
            name, val = safe_str(c.get("name"), "").strip(), safe_str(c.get("value"), "").strip()
            if name and val and val.lower() != "deleted":
                cookie_map[name] = val
        for h in req.get("headers") or []:
            if safe_str(h.get("name"), "").lower() == "cookie" and h.get("value"):
                cookie_map.update(parse_cookie_header(str(h["value"])))

        for c in res.get("cookies") or []:
            name, val = safe_str(c.get("name"), "").strip(), safe_str(c.get("value"), "").strip()
            exp = safe_str(c.get("expires"), "").lower()
            if not name or not val or val.lower() == "deleted":
                continue
            if "1970" in exp:
                continue
            cookie_map[name] = val
        for h in res.get("headers") or []:
            if safe_str(h.get("name"), "").lower() == "set-cookie" and h.get("value"):
                raw_sc = str(h["value"])
                first_pair = raw_sc.split(";", 1)[0].strip()
                if "=" in first_pair:
                    ck, cv = first_pair.split("=", 1)
                    if ck.strip() and not _is_expired_set_cookie(raw_sc, cv):
                        cookie_map[ck.strip()] = cv.strip()

    if not cookie_map:
        return ""
    return "; ".join(f"{k}={v}" for k, v in cookie_map.items())


def extract_ig_cookie_from_har(har_path: str) -> str:
    return extract_domain_cookie_from_har(har_path, ("instagram.com",))


def extract_x_cookie_from_har(har_path: str) -> str:
    return extract_domain_cookie_from_har(har_path, ("x.com", "twitter.com"))


def extract_gh_cookie_from_har(har_path: str) -> str:
    return extract_domain_cookie_from_har(har_path, ("github.com",))


def extract_tt_cookie_from_har(har_path: str) -> str:
    return extract_domain_cookie_from_har(har_path, ("tiktok.com",))


def extract_li_cookie_from_har(har_path: str) -> str:
    return extract_domain_cookie_from_har(har_path, ("linkedin.com",))


def default_config() -> Dict[str, str]:
    return {
        "cookie": "",
        "ig_cookie": "",
        "x_cookie": "",
        "gh_cookie": "",
        "tt_cookie": "",
        "tt_headless": "true",
        "tt_block_media": "true",
        "li_cookie": "",
        "li_headless": "true",
        "li_block_media": "true",
        "li_auto_screenshot": "true",
        "li_keep_screenshots": "false",
        "li_nav_retries": "10",
        "proxy": "",
        "lang": "vi",
        "last_batch_plan": "",
        "min_reward": "0",
        "max_consec_fail": "3",
        "auto_delay_sec": "3",
        "sound_alerts": "true",
        "task_sort": "reward",
        "skip_leveled": "false",
    }


def load_config(config_path: Optional[Path] = None) -> Dict[str, str]:
    cfg = default_config()
    candidates = [config_path] if config_path else [DEFAULT_CONFIG_FILE, LEGACY_CONFIG_FILE]
    bool_keys = (
        "tt_headless", "tt_block_media",
        "li_headless", "li_block_media", "li_auto_screenshot", "li_keep_screenshots",
        "sound_alerts", "skip_leveled",
    )
    for path in candidates:
        if path and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw:
                    for key in list(cfg.keys()):
                        if key in raw and raw[key] is not None:
                            val = str(raw[key]).strip()
                            if key in bool_keys:
                                cfg[key] = "true" if parse_bool(val, cfg[key] == "true") else "false"
                            elif key == "lang":
                                cfg[key] = val or "vi"
                            elif key == "task_sort":
                                cfg[key] = val or "reward"
                            else:
                                cfg[key] = val
                    break
            except Exception:
                pass

    env_map = {
        "PRSOCIAL_COOKIE": "cookie",
        "IG_COOKIE": "ig_cookie",
        "X_COOKIE": "x_cookie",
        "GH_COOKIE": "gh_cookie",
        "TT_COOKIE": "tt_cookie",
        "LI_COOKIE": "li_cookie",
        "PRSOCIAL_PROXY": "proxy",
    }
    for env_key, cfg_key in env_map.items():
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key].strip()
    if not os.environ.get("GH_COOKIE") and os.environ.get("GITHUB_TOKEN"):
        cfg["gh_cookie"] = os.environ["GITHUB_TOKEN"].strip()
    if not os.environ.get("TT_COOKIE") and os.environ.get("TIKTOK_COOKIE"):
        cfg["tt_cookie"] = os.environ["TIKTOK_COOKIE"].strip()
    if not os.environ.get("LI_COOKIE") and os.environ.get("LINKEDIN_COOKIE"):
        cfg["li_cookie"] = os.environ["LINKEDIN_COOKIE"].strip()
    return cfg


def save_config(cfg: Dict[str, str], config_path: Optional[Path] = None) -> Path:
    """Ghi file cấu hình nguyên tử (atomic write qua file tạm + os.replace)."""
    target = config_path or DEFAULT_CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    base = default_config()
    payload = {k: str(cfg.get(k, base[k])).strip() for k in base}
    payload["lang"] = payload["lang"] or "vi"
    payload["task_sort"] = payload["task_sort"] or "reward"
    bool_keys = (
        "tt_headless", "tt_block_media",
        "li_headless", "li_block_media", "li_auto_screenshot", "li_keep_screenshots",
        "sound_alerts", "skip_leveled",
    )
    for bkey in bool_keys:
        payload[bkey] = "true" if parse_bool(payload[bkey], base[bkey] == "true") else "false"

    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, target)
    return target


class SessionLogger:
    """Ghi nhật ký thực thi nhiệm vụ dạng JSONL (không chứa cookie/bí mật) & xuất CSV."""

    def __init__(self, path: Path = SESSION_LOG_FILE):
        self.path = path

    def log_event(
        self,
        task_id: str,
        platform: str,
        action: str,
        status: str,
        reward_usd: float = 0.0,
        pending_usd: float = 0.0,
        auto_used: bool = False,
        target: str = "",
        detail: str = "",
    ) -> None:
        entry = {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "task_id": str(task_id),
            "platform": canonical_platform(platform),
            "action": (action or "").lower(),
            "status": status,
            "reward_usd": round(safe_float(reward_usd), 6),
            "pending_usd": round(safe_float(pending_usd), 6),
            "auto_used": bool(auto_used),
            "target": (target or "")[:200],
            "detail": (detail or "")[:240],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def read_recent(self, limit: int = 100) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        rows: List[Dict[str, Any]] = []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in lines[-max(1, limit):]:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except json.JSONDecodeError:
                    continue
        except Exception:
            return []
        rows.reverse()
        return rows

    def summarize(self, max_scan: int = 2000) -> Dict[str, Any]:
        entries = self.read_recent(limit=max_scan)
        today_prefix = datetime.now().strftime("%Y-%m-%d")
        out: Dict[str, Any] = {
            "total": len(entries),
            "approved": 0,
            "queued": 0,
            "submitted": 0,
            "skipped": 0,
            "auto_ok": 0,
            "earned_usd": 0.0,
            "pending_usd": 0.0,
            "today_earned_usd": 0.0,
            "today_approved": 0,
            "by_platform": {},
        }
        by_plat: Dict[str, Dict[str, Any]] = {}
        for e in entries:
            st = safe_str(e.get("status"), "")
            pk = canonical_platform(safe_str(e.get("platform"), ""))
            rw = safe_float(e.get("reward_usd"))
            pd = safe_float(e.get("pending_usd"))
            is_today = safe_str(e.get("at"), "").startswith(today_prefix)

            pstat = by_plat.setdefault(pk, {"done": 0, "skipped": 0, "earned": 0.0, "pending": 0.0})
            if st == "approved":
                out["approved"] += 1
                out["earned_usd"] += rw
                pstat["done"] += 1
                pstat["earned"] += rw
                if is_today:
                    out["today_approved"] += 1
                    out["today_earned_usd"] += rw
            elif st == "queued":
                out["queued"] += 1
                out["pending_usd"] += pd
                pstat["done"] += 1
                pstat["pending"] += pd
            elif st == "submitted":
                out["submitted"] += 1
                out["pending_usd"] += pd
                pstat["done"] += 1
                pstat["pending"] += pd
            elif st in ("skipped", "error", "auto_skip"):
                out["skipped"] += 1
                pstat["skipped"] += 1
            if e.get("auto_used") and st in ("approved", "queued", "submitted"):
                out["auto_ok"] += 1
        out["by_platform"] = by_plat
        return out

    def export_csv(self, dest_path: Path, limit: int = 5000) -> int:
        entries = self.read_recent(limit=limit)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        fields = [
            "at", "task_id", "platform", "action", "status",
            "reward_usd", "pending_usd", "auto_used", "target", "detail",
        ]
        with open(dest_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            for row in entries:
                writer.writerow({k: row.get(k, "") for k in fields})
        return len(entries)


def extract_cab_data(html_text: str) -> Optional[Dict[str, Any]]:
    if not html_text:
        return None
    m = CAB_DATA_RE.search(html_text)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def extract_instagram_username(target_url: str, fallback_target: str = "") -> str:
    """Chuẩn hóa URL hoặc @username thành username Instagram thuần túy."""
    reserved = {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv"}
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if s.startswith("@"):
            u = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if u and u.lower() not in reserved:
                return u
        if host_matches_domain(s, ("instagram.com",)):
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


def extract_x_username(target_url: str, fallback_target: str = "") -> str:
    """Chuẩn hóa URL x.com / twitter.com hoặc @username thành handle X thuần túy."""
    reserved = {
        "i", "home", "explore", "notifications", "messages", "settings",
        "search", "compose", "intent", "hashtag", "tos", "privacy", "login", "signup",
    }
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if s.startswith("@"):
            u = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if u and u.lower() not in reserved:
                return u
        if host_matches_domain(s, ("x.com", "twitter.com")):
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            parsed = urllib.parse.urlparse(s)
            segs = [seg for seg in parsed.path.split("/") if seg]
            if segs:
                first = segs[0].lstrip("@")
                if first.lower() not in reserved:
                    return first
        elif re.match(r"^[A-Za-z0-9_]{1,20}$", s) and s.lower() not in reserved:
            return s
    return ""


def extract_github_target(target_url: str, fallback_target: str = "") -> Tuple[str, str]:
    """
    Trích xuất (owner_or_username, repo_name) từ URL hoặc chuỗi mục tiêu GitHub.
    - Trang cá nhân: https://github.com/octocat -> ("octocat", "")
    - Kho mã nguồn : https://github.com/octocat/Hello-World -> ("octocat", "Hello-World")
    """
    reserved = {
        "settings", "notifications", "explore", "topics", "trending", "collections",
        "events", "sponsors", "login", "signup", "sessions", "users", "orgs",
        "marketplace", "pulls", "issues", "codespaces", "features", "enterprise",
        "pricing", "security", "about", "site", "search", "new", "organizations",
    }
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if s.startswith("@"):
            u = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if u and u.lower() not in reserved:
                return u, ""
        if host_matches_domain(s, ("github.com",)):
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            parsed = urllib.parse.urlparse(s)
            segs = [seg for seg in parsed.path.split("/") if seg]
            if segs:
                owner = segs[0].lstrip("@")
                if owner.lower() in reserved:
                    continue
                if len(segs) >= 2:
                    repo = segs[1][:-4] if segs[1].endswith(".git") else segs[1]
                    return owner, repo
                return owner, ""
        elif "/" in s and "://" not in s:
            parts = [p.strip().lstrip("@") for p in s.split("/") if p.strip()]
            if len(parts) >= 2 and parts[0].lower() not in reserved:
                repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
                return parts[0], repo
        elif re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$", s) and s.lower() not in reserved:
            return s, ""
    return "", ""


def extract_tiktok_username(target_url: str, fallback_target: str = "") -> str:
    """Chuẩn hóa URL tiktok.com hoặc @username thành username TikTok thuần túy."""
    reserved = {
        "explore", "following", "foryou", "live", "messages", "notifications",
        "upload", "login", "signup", "search", "tag", "music", "video",
        "photo", "t", "share", "embed", "business", "creators",
    }
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if s.startswith("@"):
            u = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if u and u.lower() not in reserved:
                return u
        if host_matches_domain(s, ("tiktok.com",)):
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            parsed = urllib.parse.urlparse(s)
            segs = [seg for seg in parsed.path.split("/") if seg]
            if segs:
                first = segs[0]
                if first.startswith("@"):
                    u = first.lstrip("@")
                    if u and u.lower() not in reserved:
                        return u
                elif first.lower() not in reserved and re.match(r"^[A-Za-z0-9_.]{1,30}$", first):
                    return first
        elif re.match(r"^[A-Za-z0-9_.]{1,30}$", s) and s.lower() not in reserved:
            return s
    return ""


def extract_tiktok_video_id(target_url: str, fallback_target: str = "") -> str:
    """Trích xuất ID video/ảnh TikTok (aweme_id) từ URL hoặc chuỗi số."""
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if re.match(r"^\d{15,22}$", s):
            return s
        m = re.search(r"(?:^|/)(?:video|photo|v)/(\d{15,22})", s)
        if m:
            return m.group(1)
        if host_matches_domain(s, ("tiktok.com",)):
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
            for k in ("item_id", "video_id", "aweme_id"):
                vals = qs.get(k) or []
                if vals and re.match(r"^\d{15,22}$", vals[0]):
                    return vals[0]
    return ""


def is_tiktok_short_url(url: str) -> bool:
    s = (url or "").strip()
    if not s:
        return False
    return host_matches_domain(s, ("vt.tiktok.com", "vm.tiktok.com")) or (
        host_matches_domain(s, ("tiktok.com",)) and "/t/" in s.lower()
    )


def extract_linkedin_target(target_url: str, fallback_target: str = "") -> Tuple[str, str, str]:
    """
    Chuẩn hóa mục tiêu LinkedIn thành (kind, slug, canonical_url).
    - Công ty : https://www.linkedin.com/company/cnbm_official -> ("company", "cnbm_official", "...")
    - Cá nhân : @asif-reza53 hoặc /in/asif-reza53 -> ("profile", "asif-reza53", "...")
    - Trường  : /school/... -> ("school", ...), /showcase/... -> ("company", ...)
    """
    reserved = {
        "feed", "jobs", "messaging", "notifications", "mynetwork", "search",
        "login", "signup", "uas", "checkpoint", "authwall", "sales", "learning",
        "help", "legal", "about", "pulse", "events", "groups", "posts",
    }
    for raw in (target_url, fallback_target):
        s = safe_str(raw, "").strip()
        if not s:
            continue
        if s.startswith("@"):
            slug = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if slug and slug.lower() not in reserved:
                return "profile", slug, f"{LI_BASE}/in/{slug}/"
        if host_matches_domain(s, ("linkedin.com",)):
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            parsed = urllib.parse.urlparse(s)
            segs = [seg for seg in parsed.path.split("/") if seg]
            if len(segs) >= 2:
                prefix = segs[0].lower()
                slug = segs[1].strip()
                if prefix in ("company", "showcase"):
                    return "company", slug, f"{LI_BASE}/{prefix}/{slug}/"
                if prefix == "school":
                    return "school", slug, f"{LI_BASE}/school/{slug}/"
                if prefix in ("in", "pub"):
                    return "profile", slug, f"{LI_BASE}/in/{slug}/"
            if segs and segs[0].lower() not in reserved:
                return "url", segs[0], s
        elif re.match(r"^[A-Za-z0-9._-]{2,80}$", s) and s.lower() not in reserved:
            return "company", s, f"{LI_BASE}/company/{s}/"
    return "", "", ""


# ============================================================================
# LỚP CƠ SỞ HTTP CLIENT (CHUNG PROXY, SESSION & RETRY/BACKOFF)
# ============================================================================

class BaseWebClient:
    """Lớp nền dùng chung cho các client HTTP (hỗ trợ curl_cffi, requests & proxy)."""

    def __init__(self, cookie: str = "", timeout: int = 20, proxy: str = ""):
        self.cookie = (cookie or "").strip()
        self.timeout = timeout
        self.proxy = (proxy or "").strip()
        self.last_status_code: int = 0
        self.last_error: str = ""
        self.session = self._create_session()

    def _create_session(self) -> Any:
        sess = http_lib.Session(impersonate="chrome") if USING_CURL_CFFI else http_lib.Session()
        proxies = parse_proxy_for_requests(self.proxy)
        if proxies:
            try:
                sess.proxies = proxies
            except Exception:
                pass
        return sess

    def set_proxy(self, proxy: str) -> None:
        new_p = (proxy or "").strip()
        if new_p != self.proxy:
            self.proxy = new_p
            self.close_session()
            self.session = self._create_session()

    def close_session(self) -> None:
        if self.session is not None and hasattr(self.session, "close"):
            try:
                self.session.close()
            except Exception:
                pass

    @staticmethod
    def _retry_after_seconds(resp: Any, default_wait: float = 1.5, cap: float = 15.0) -> float:
        try:
            headers = getattr(resp, "headers", None) or {}
            ra = headers.get("Retry-After") or headers.get("retry-after")
            if ra is not None:
                val = safe_float(str(ra).strip(), default_wait)
                return min(cap, max(0.5, val))
        except Exception:
            pass
        return default_wait

    def _absorb_response_cookies(self, resp: Any) -> None:
        """Cập nhật cookie quay vòng (như csrftoken mới) nếu server trả Set-Cookie hợp lệ."""
        if not self.cookie:
            return
        try:
            resp_cookies = getattr(resp, "cookies", None)
            if not resp_cookies:
                return
            updates: Dict[str, str] = {}
            if hasattr(resp_cookies, "items"):
                for k, v in resp_cookies.items():
                    if k and v:
                        updates[str(k)] = str(v)
            if updates:
                self.cookie = merge_cookie_headers(self.cookie, updates)
        except Exception:
            pass


# ============================================================================
# INSTAGRAM WEB GRAPHQL CLIENT (TỰ ĐỘNG FOLLOW + SESSION CACHE + AUTO RETRY)
# ============================================================================

class InstagramWebClient(BaseWebClient):
    """Thực hiện thao tác Theo dõi (Follow) trên Instagram Web qua GraphQL usePolarisFollowMutation."""

    def __init__(self, cookie: str = "", timeout: int = 20, proxy: str = ""):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self._req_counter = 1
        self._session_tokens: Dict[str, Any] = {}
        self._session_tokens_ts: float = 0.0
        self._uid_cache: Dict[str, str] = {}

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._session_tokens = {}
        self._session_tokens_ts = 0.0
        self._uid_cache.clear()

    @property
    def is_configured(self) -> bool:
        c = parse_cookie_header(self.cookie)
        return bool(self.cookie and (c.get("sessionid") or c.get("csrftoken")))

    def get_logged_in_uid(self) -> str:
        c = parse_cookie_header(self.cookie)
        return c.get("ds_user_id", "")

    def _base_headers(self, referer: str = f"{IG_BASE}/", is_graphql: bool = False) -> Dict[str, str]:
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
        if is_graphql:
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
        if not token:
            return "26291"
        return f"2{sum(ord(ch) for ch in token)}"

    def verify_auth(self) -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình Cookie (cần sessionid / csrftoken)"}
        c = parse_cookie_header(self.cookie)
        if not c.get("sessionid"):
            return {"ok": False, "detail": "Thiếu sessionid trong Instagram Cookie"}
        try:
            resp = self.session.get(
                f"{IG_BASE}/accounts/edit/",
                headers=self._base_headers(referer=f"{IG_BASE}/", is_graphql=False),
                timeout=min(self.timeout, 15),
                allow_redirects=True,
            )
            final_url = safe_str(getattr(resp, "url", ""), "")
            if "/accounts/login" in final_url or "/challenge" in final_url:
                return {"ok": False, "auth_expired": True, "detail": "Cookie đã hết hạn hoặc bị checkpoint"}
            if resp.status_code == 200:
                uid = self.get_logged_in_uid() or "-"
                return {"ok": True, "detail": f"Hợp lệ (ds_user_id: {uid})"}
            if resp.status_code == 429:
                return {"ok": False, "rate_limited": True, "detail": "Instagram đang giới hạn tốc độ (HTTP 429)"}
            return {"ok": False, "detail": f"Instagram trả về HTTP {resp.status_code}"}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối: {exc}"}

    def _lookup_user_id_fast(self, username: str, referer: str) -> str:
        key = username.lower()
        if key in self._uid_cache:
            return self._uid_cache[key]
        try:
            info_headers = self._base_headers(referer=referer, is_graphql=True)
            info_headers.pop("Content-Type", None)
            info_headers.pop("x-fb-friendly-name", None)
            r_info = self.session.get(
                f"{IG_BASE}/api/v1/users/web_profile_info/?username={urllib.parse.quote(username)}",
                headers=info_headers,
                timeout=min(self.timeout, 12),
            )
            self._absorb_response_cookies(r_info)
            if r_info.status_code == 200:
                j_info = r_info.json()
                uid = safe_str(((j_info.get("data") or {}).get("user") or {}).get("id"), "")
                if uid and uid != "-":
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
                headers=self._base_headers(referer=f"{IG_BASE}/", is_graphql=False),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối Instagram: {exc}"}

        if resp.status_code == 404:
            return {"ok": False, "not_found": True, "error": f"Tài khoản Instagram @{username} không tồn tại (HTTP 404)."}
        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ (HTTP 429)."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"Instagram trả về HTTP {resp.status_code} khi mở @{username}."}

        final_url = safe_str(getattr(resp, "url", ""), profile_url)
        if "/accounts/login" in final_url or "/challenge" in final_url:
            self._session_tokens = {}
            return {
                "ok": False,
                "auth_expired": True,
                "error": "Cookie Instagram đã hết hạn hoặc tài khoản đang bị checkpoint/login.",
            }

        html_txt = resp.text or ""

        def find_pat(pat: str, default: str = "") -> str:
            m = re.search(pat, html_txt)
            return m.group(1) if m else default

        fb_dtsg = find_pat(r'\["DTSGInitialData",\[\],\{"token":"([^"]+)"') or find_pat(r'"dtsg":\{"token":"([^"]+)"')
        lsd = find_pat(r'\["LSD",\[\],\{"token":"([^"]+)"', "gqT7CsO0GQv0OewJfbPtgv")
        html_csrf = find_pat(r'"csrf_token":"([^"]+)"')
        if html_csrf:
            csrftoken = html_csrf

        actor_id = (
            find_pat(r'"actorID":"(\d+)"')
            or find_pat(r'"NON_FACEBOOK_USER_ID":"(\d+)"')
            or ds_user_id
            or "0"
        )
        spin_r = find_pat(r'"__spin_r":(\d+)', "1058357123")
        spin_b = find_pat(r'"__spin_b":"([^"]+)"', "trunk")
        spin_t = find_pat(r'"__spin_t":(\d+)', str(int(time.time())))
        hsi = find_pat(r'"hsi":"([^"]+)"', "7717733061462376731")
        hs = find_pat(r'"haste_session":"([^"]+)"', "20797.HYP:instagram_web_pkg.2.1...0")
        jazoest = find_pat(r'jazoest=(\d+)') or self._compute_jazoest(fb_dtsg or csrftoken)

        target_user_id = (
            find_pat(r'"profile_id":"(\d+)"')
            or find_pat(r'"page_id":"profilePage_(\d+)"')
            or find_pat(r'"props":\{"id":"(\d+)"')
            or find_pat(r'"container_id":"(\d+)"')
        )
        if not target_user_id:
            target_user_id = self._lookup_user_id_fast(username, profile_url)

        if not target_user_id:
            return {
                "ok": False,
                "error": f"Không lấy được user_id của @{username} (có thể Cookie Instagram chưa đăng nhập hoặc bị chặn).",
            }
        self._uid_cache[username.lower()] = target_user_id

        if not fb_dtsg:
            return {
                "ok": False,
                "auth_expired": True,
                "error": "Không tìm thấy token fb_dtsg trong trang Instagram (hãy cập nhật lại Instagram Cookie mới).",
            }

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
        ctx["username"] = username
        ctx["profile_url"] = profile_url
        ctx["target_user_id"] = target_user_id
        return ctx

    def follow_username(self, username: str) -> Dict[str, Any]:
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return {"ok": False, "error": "Username Instagram mục tiêu không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình Instagram Cookie (nhấn [I] để nhập)."}

        for attempt in range(2):
            used_cache = bool(self._session_tokens and attempt == 0)
            ctx = self._extract_profile_context(clean_user, force_refresh=(attempt == 1))
            if not ctx.get("ok"):
                return ctx

            self._req_counter += 1
            req_tag = format(self._req_counter, "x")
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
                "__req": req_tag,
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

            headers = self._base_headers(referer=ctx["profile_url"], is_graphql=True)
            headers["x-csrftoken"] = ctx["csrftoken"]
            headers["x-fb-lsd"] = ctx["lsd"]

            try:
                resp = self.session.post(
                    f"{IG_BASE}/api/graphql",
                    headers=headers,
                    data=form_data,
                    timeout=self.timeout,
                )
                self._absorb_response_cookies(resp)
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi gửi GraphQL Follow: {exc}"}

            if resp.status_code == 429:
                return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ Follow (HTTP 429)."}

            if resp.status_code in (400, 401, 403) and used_cache and attempt == 0:
                self._session_tokens = {}
                continue

            if resp.status_code != 200:
                self._session_tokens = {}
                return {
                    "ok": False,
                    "auth_expired": resp.status_code in (401, 403),
                    "error": f"Instagram GraphQL trả về HTTP {resp.status_code}",
                    "raw": (resp.text or "")[:250],
                }

            raw_txt = resp.text or ""
            if raw_txt.startswith("for (;;);"):
                raw_txt = raw_txt[len("for (;;);"):]

            try:
                res_json = json.loads(raw_txt)
            except Exception:
                return {"ok": False, "error": "Phản hồi Instagram không phải JSON hợp lệ.", "raw": raw_txt[:250]}

            if res_json.get("errors"):
                err_msg = safe_str(res_json["errors"][0].get("message"), "GraphQL error")
                err_low = err_msg.lower()
                if used_cache and attempt == 0 and any(k in err_low for k in ("token", "csrf", "dtsg", "lsd", "stale")):
                    self._session_tokens = {}
                    continue
                is_auth = any(k in err_low for k in ("login_required", "checkpoint", "not logged in"))
                is_rl = any(k in err_low for k in ("feedback_required", "rate limit", "try again later", "please wait"))
                return {
                    "ok": False,
                    "auth_expired": is_auth,
                    "rate_limited": is_rl,
                    "error": f"Instagram từ chối Follow: {err_msg}",
                    "raw": res_json,
                }

            friendship_node = (res_json.get("data") or {}).get("xdt_create_friendship") or {}
            f_status = friendship_node.get("friendship_status") or {}
            is_following = bool(f_status.get("following"))
            is_requested = bool(f_status.get("outgoing_request"))

            if is_following or is_requested:
                return {
                    "ok": True,
                    "username": friendship_node.get("username") or clean_user,
                    "target_user_id": ctx["target_user_id"],
                    "following": is_following,
                    "outgoing_request": is_requested,
                }

            return {
                "ok": False,
                "error": "Instagram không xác nhận trạng thái following=true (có thể bị giới hạn thao tác).",
                "raw": res_json,
            }

        return {"ok": False, "error": f"Không thể Follow @{clean_user} sau khi làm mới token."}


# ============================================================================
# X / TWITTER WEB CLIENT (UID CACHE + ALREADY-FOLLOW CHECK + RATE LIMIT)
# ============================================================================

class XWebClient(BaseWebClient):
    """Thực hiện thao tác Theo dõi (Follow) trên X / Twitter Web qua REST v1.1 & GraphQL."""

    def __init__(self, cookie: str = "", timeout: int = 20, proxy: str = ""):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self._uid_cache: Dict[str, str] = {}

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._uid_cache.clear()

    @property
    def is_configured(self) -> bool:
        c = parse_cookie_header(self.cookie)
        return bool(self.cookie and c.get("auth_token") and c.get("ct0"))

    def get_logged_in_uid(self) -> str:
        c = parse_cookie_header(self.cookie)
        twid = urllib.parse.unquote(c.get("twid", ""))
        if "=" in twid:
            return twid.split("=", 1)[-1]
        return ""

    def _x_headers(self, referer: str = f"{X_BASE}/home") -> Dict[str, str]:
        c = parse_cookie_header(self.cookie)
        ct0 = c.get("ct0", "")
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept": "*/*",
            "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {X_BEARER_TOKEN}",
            "Origin": X_BASE,
            "Referer": referer,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "x-csrf-token": ct0,
            "x-twitter-active-user": "yes",
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-client-language": "en",
        }
        if not USING_CURL_CFFI:
            h["Accept-Encoding"] = "gzip, deflate"
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def verify_auth(self) -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình Cookie (bắt buộc có auth_token & ct0)"}
        try:
            r = self.session.get(
                f"{X_BASE}/i/api/1.1/account/verify_credentials.json?skip_status=true",
                headers=self._x_headers(),
                timeout=min(self.timeout, 15),
            )
            self._absorb_response_cookies(r)
            if r.status_code == 200:
                j = r.json()
                sn = safe_str(j.get("screen_name"), "")
                uid = safe_str(j.get("id_str"), self.get_logged_in_uid() or "-")
                return {"ok": True, "detail": f"Hợp lệ (@{sn}, ID: {uid})" if sn else f"Hợp lệ (ID: {uid})"}
            if r.status_code == 429:
                return {"ok": False, "rate_limited": True, "detail": "X đang giới hạn tốc độ (HTTP 429)"}
            if r.status_code in (401, 403):
                return {"ok": False, "auth_expired": True, "detail": f"Cookie hết hạn hoặc bị khóa (HTTP {r.status_code})"}
            return {"ok": False, "detail": f"X trả về HTTP {r.status_code}"}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối: {exc}"}

    def _resolve_user_info(self, username: str) -> Dict[str, Any]:
        key = username.lower()
        profile_url = f"{X_BASE}/{username}"
        headers = self._x_headers(referer=profile_url)

        try:
            r = self.session.get(
                f"{X_BASE}/i/api/1.1/users/show.json?screen_name={urllib.parse.quote(username)}",
                headers=headers,
                timeout=self.timeout,
            )
            self._absorb_response_cookies(r)
            if r.status_code == 200:
                j = r.json()
                uid = safe_str(j.get("id_str") or j.get("id"), "")
                if uid and uid != "-":
                    self._uid_cache[key] = uid
                    return {
                        "ok": True,
                        "uid": uid,
                        "screen_name": j.get("screen_name") or username,
                        "already_following": bool(j.get("following")),
                    }
            elif r.status_code == 429:
                return {"ok": False, "rate_limited": True, "error": "X API đang giới hạn tốc độ (HTTP 429)."}
            elif r.status_code in (401, 403):
                return {"ok": False, "auth_expired": True, "error": f"Cookie X hết hạn hoặc bị khóa (HTTP {r.status_code})."}
            elif r.status_code == 404:
                return {"ok": False, "not_found": True, "error": f"Tài khoản X @{username} không tồn tại (HTTP 404)."}
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối X API: {exc}"}

        if key in self._uid_cache:
            return {"ok": True, "uid": self._uid_cache[key], "screen_name": username, "already_following": False}

        try:
            variables = json.dumps({"screen_name": username, "withSafetyModeUserFields": True}, separators=(",", ":"))
            features = json.dumps(
                {
                    "hidden_profile_subscriptions_enabled": True,
                    "rweb_tipjar_consumption_enabled": True,
                    "responsive_web_graphql_exclude_directive_enabled": True,
                    "verified_phone_label_enabled": False,
                    "subscriptions_verification_info_is_identity_verified_enabled": True,
                    "subscriptions_verification_info_verified_since_enabled": True,
                    "highlights_tweets_tab_ui_enabled": True,
                    "responsive_web_twitter_article_notes_tab_enabled": True,
                    "subscriptions_feature_can_gift_premium": True,
                    "creator_subscriptions_tweet_preview_api_enabled": True,
                    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
                    "responsive_web_graphql_timeline_navigation_enabled": True,
                },
                separators=(",", ":"),
            )
            q = urllib.parse.urlencode({"variables": variables, "features": features})
            r_gql = self.session.get(
                f"{X_BASE}/i/api/graphql/xmU6X_CKVnQ5lSrCbAmJsg/UserByScreenName?{q}",
                headers=headers,
                timeout=self.timeout,
            )
            self._absorb_response_cookies(r_gql)
            if r_gql.status_code == 200:
                jg = r_gql.json()
                res_node = (((jg.get("data") or {}).get("user") or {}).get("result")) or {}
                uid = safe_str(res_node.get("rest_id"), "")
                if uid and uid != "-":
                    self._uid_cache[key] = uid
                    legacy = res_node.get("legacy") or {}
                    return {
                        "ok": True,
                        "uid": uid,
                        "screen_name": legacy.get("screen_name") or username,
                        "already_following": bool(legacy.get("following")),
                    }
        except Exception:
            pass

        return {"ok": False, "error": f"Không lấy được user_id của @{username} trên X."}

    def follow_username(self, username: str) -> Dict[str, Any]:
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return {"ok": False, "error": "Username X/Twitter mục tiêu không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình X Cookie (nhấn [X] để nhập auth_token & ct0)."}

        uinfo = self._resolve_user_info(clean_user)
        if not uinfo.get("ok"):
            return uinfo

        uid = uinfo["uid"]
        if uinfo.get("already_following"):
            return {
                "ok": True,
                "username": uinfo.get("screen_name") or clean_user,
                "target_user_id": uid,
                "following": True,
                "already_done": True,
            }

        headers = self._x_headers(referer=f"{X_BASE}/{clean_user}")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        payload = {
            "include_profile_interstitial_type": "1",
            "include_blocking": "1",
            "include_blocked_by": "1",
            "include_followed_by": "1",
            "include_want_retweets": "1",
            "include_mute_edge": "1",
            "include_can_dm": "1",
            "include_can_media_tag": "1",
            "include_ext_is_blue_verified": "1",
            "include_ext_verified_type": "1",
            "include_ext_profile_image_shape": "1",
            "skip_status": "1",
            "user_id": uid,
        }

        try:
            resp = self.session.post(
                f"{X_BASE}/i/api/1.1/friendships/create.json",
                headers=headers,
                data=payload,
                timeout=self.timeout,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi gửi lệnh Follow X: {exc}"}

        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "X API đang giới hạn tốc độ Follow (HTTP 429)."}

        if resp.status_code != 200:
            err_msg = f"X API trả về HTTP {resp.status_code}"
            is_auth = resp.status_code in (401, 403)
            is_rl = False
            try:
                j_err = resp.json()
                if j_err.get("errors"):
                    e0 = j_err["errors"][0]
                    code = safe_int(e0.get("code"), 0)
                    msg = safe_str(e0.get("message"), "")
                    err_msg = f"X từ chối Follow: {msg} (code {code})"
                    if code in (32, 64, 89, 215, 326, 353):
                        is_auth = True
                    if code in (88, 161, 344):
                        is_rl = True
            except Exception:
                pass
            return {"ok": False, "auth_expired": is_auth, "rate_limited": is_rl, "error": err_msg}

        try:
            data = resp.json()
        except Exception:
            return {"ok": False, "error": "Phản hồi X API không hợp lệ."}

        if data.get("id_str") or data.get("following") or data.get("follow_request_sent"):
            return {
                "ok": True,
                "username": data.get("screen_name") or clean_user,
                "target_user_id": safe_str(data.get("id_str") or uid),
                "following": bool(data.get("following", True)),
            }

        return {"ok": False, "error": "X không xác nhận trạng thái following=true."}


# ============================================================================
# GITHUB WEB / API CLIENT (HTML.UNESCAPE + AUTH CHECK + RATE LIMIT)
# ============================================================================

class GitHubWebClient(BaseWebClient):
    """Thực hiện thao tác Theo dõi (Follow), Đánh sao (Star) và Fork trên GitHub."""

    def __init__(self, cookie: str = "", timeout: int = 20, proxy: str = ""):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self._cached_login = ""

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._cached_login = ""

    def _is_token_mode(self) -> bool:
        val = self.cookie.strip()
        if not val:
            return False
        if val.lower().startswith("bearer ") or val.lower().startswith("token "):
            return True
        if "=" not in val and (
            val.startswith(("ghp_", "github_pat_", "gho_", "ghu_", "ghs_"))
            or len(val) >= 36
        ):
            return True
        return False

    def _raw_token(self) -> str:
        val = self.cookie.strip()
        for prefix in ("Bearer ", "bearer ", "Token ", "token "):
            if val.startswith(prefix):
                return val[len(prefix):].strip()
        return val

    @property
    def is_configured(self) -> bool:
        if not self.cookie:
            return False
        if self._is_token_mode():
            return True
        c = parse_cookie_header(self.cookie)
        return bool(
            c.get("user_session")
            or c.get("__Host-user_session_same_site")
            or c.get("dotcom_user")
        )

    def get_logged_in_user(self) -> str:
        if self._cached_login:
            return self._cached_login
        if not self.cookie:
            return ""
        if self._is_token_mode():
            return "Token-Auth"
        c = parse_cookie_header(self.cookie)
        return c.get("dotcom_user", "")

    def _web_headers(self, referer: str = f"{GH_BASE}/", is_post: bool = False) -> Dict[str, str]:
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.8",
            "Referer": referer,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
        }
        if not USING_CURL_CFFI:
            h["Accept-Encoding"] = "gzip, deflate"
        if self.cookie:
            h["Cookie"] = self.cookie
        if is_post:
            h.update({
                "Origin": GH_BASE,
                "Content-Type": "application/x-www-form-urlencoded",
            })
        return h

    def _api_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": f"PRSocial-WebCabinet-Client/{VERSION}",
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._raw_token()}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def verify_auth(self) -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình GitHub Cookie/Token"}
        try:
            if self._is_token_mode():
                r = self.session.get(
                    f"{GH_API_BASE}/user",
                    headers=self._api_headers(),
                    timeout=min(self.timeout, 15),
                )
                if r.status_code == 200:
                    login = safe_str(r.json().get("login"), "")
                    if login:
                        self._cached_login = login
                    return {"ok": True, "detail": f"Token hợp lệ (@{login})"}
                if r.status_code == 401:
                    return {"ok": False, "auth_expired": True, "detail": "Token GitHub không hợp lệ/đã thu hồi"}
                if r.status_code in (403, 429):
                    return {"ok": False, "rate_limited": True, "detail": f"GitHub API giới hạn (HTTP {r.status_code})"}
                return {"ok": False, "detail": f"GitHub API trả về HTTP {r.status_code}"}

            r = self.session.get(
                f"{GH_BASE}/settings/profile",
                headers=self._web_headers(),
                timeout=min(self.timeout, 15),
                allow_redirects=True,
            )
            final_url = safe_str(getattr(r, "url", ""), "")
            if "/login" in final_url or "/sessions" in final_url:
                return {"ok": False, "auth_expired": True, "detail": "Cookie GitHub đã hết hạn"}
            login = self._extract_logged_user_from_html(r.text or "")
            if login:
                self._cached_login = login
                return {"ok": True, "detail": f"Cookie hợp lệ (@{login})"}
            return {"ok": False, "auth_expired": True, "detail": "Không thấy user-login (Cookie chưa đăng nhập)"}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối: {exc}"}

    @staticmethod
    def _extract_logged_user_from_html(html_txt: str) -> str:
        m = re.search(r'<meta[^>]+name=["\']user-login["\'][^>]+content=["\']([^"\']*)["\']', html_txt, re.IGNORECASE)
        if not m:
            m = re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']user-login["\']', html_txt, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    @staticmethod
    def _extract_form_token(html_txt: str, action_substr: str) -> str:
        target_low = html_lib.unescape(action_substr).lower()
        for form_m in re.finditer(r"<form\b([^>]*)>(.*?)</form>", html_txt, re.DOTALL | re.IGNORECASE):
            attrs_unesc = html_lib.unescape(form_m.group(1)).lower()
            if target_low not in attrs_unesc:
                continue
            body = form_m.group(2)
            for inp_m in re.finditer(r"<input\b([^>]*)>", body, re.IGNORECASE):
                inp_attrs = inp_m.group(1)
                if re.search(r'\bname=["\']authenticity_token["\']', inp_attrs, re.IGNORECASE):
                    val_m = re.search(r'\bvalue=["\']([^"\']+)["\']', inp_attrs, re.IGNORECASE)
                    if val_m:
                        return html_lib.unescape(val_m.group(1))
        return ""

    @staticmethod
    def _has_form_action(html_txt: str, action_substr: str) -> bool:
        target_low = html_lib.unescape(action_substr).lower()
        for form_m in re.finditer(r"<form\b([^>]*)>", html_txt, re.IGNORECASE):
            if target_low in html_lib.unescape(form_m.group(1)).lower():
                return True
        return False

    @staticmethod
    def _gh_rate_hint(resp: Any) -> str:
        try:
            headers = getattr(resp, "headers", None) or {}
            rem = headers.get("X-RateLimit-Remaining") or headers.get("x-ratelimit-remaining")
            if str(rem) == "0":
                reset_ts = safe_int(headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset"), 0)
                if reset_ts > 0:
                    wait_s = max(0, reset_ts - int(time.time()))
                    return f" (đặt lại sau {fmt_duration(wait_s)})"
        except Exception:
            pass
        return ""

    def follow_user(self, username: str) -> Dict[str, Any]:
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return {"ok": False, "error": "Username GitHub mục tiêu không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình GitHub Cookie/Token (nhấn [G] để nhập)."}

        if self._is_token_mode():
            try:
                resp = self.session.put(
                    f"{GH_API_BASE}/user/following/{urllib.parse.quote(clean_user)}",
                    headers=self._api_headers(),
                    timeout=self.timeout,
                )
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi kết nối GitHub API: {exc}"}

            if resp.status_code in (204, 200):
                return {"ok": True, "action": "follow", "target": clean_user}
            if resp.status_code == 404:
                return {"ok": False, "not_found": True, "error": f"Tài khoản GitHub @{clean_user} không tồn tại (HTTP 404)."}
            return {
                "ok": False,
                "auth_expired": resp.status_code == 401,
                "rate_limited": resp.status_code in (403, 429) and "rate" in (resp.text or "").lower(),
                "error": f"GitHub API từ chối Follow (HTTP {resp.status_code}){self._gh_rate_hint(resp)}: {(resp.text or '')[:160]}",
            }

        profile_url = f"{GH_BASE}/{clean_user}"
        try:
            resp = self.session.get(
                profile_url,
                headers=self._web_headers(referer=f"{GH_BASE}/"),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối GitHub: {exc}"}

        if resp.status_code == 404:
            return {"ok": False, "not_found": True, "error": f"Tài khoản GitHub @{clean_user} không tồn tại (HTTP 404)."}
        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "GitHub giới hạn tốc độ (HTTP 429)."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"GitHub trả về HTTP {resp.status_code} khi mở @{clean_user}."}

        final_url = safe_str(getattr(resp, "url", ""), profile_url)
        if "/login" in final_url or "/sessions" in final_url:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub đã hết hạn (chuyển hướng /login)."}

        html_txt = resp.text or ""
        logged_user = self._extract_logged_user_from_html(html_txt)
        if not logged_user:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub chưa đăng nhập hoặc đã hết hạn."}
        self._cached_login = logged_user

        if logged_user.lower() == clean_user.lower():
            return {"ok": False, "error": f"Không thể tự Follow chính tài khoản @{logged_user} của bạn."}

        follow_action = f"/users/follow?target={clean_user}"
        follow_action_q = f"/users/follow?target={urllib.parse.quote(clean_user)}"
        token = (
            self._extract_form_token(html_txt, follow_action)
            or self._extract_form_token(html_txt, follow_action_q)
        )
        if not token:
            if (
                self._has_form_action(html_txt, f"/users/unfollow?target={clean_user}")
                or self._has_form_action(html_txt, f"/users/unfollow?target={urllib.parse.quote(clean_user)}")
            ):
                return {"ok": True, "action": "follow", "target": clean_user, "already_done": True}
            return {"ok": False, "error": f"Không tìm thấy form Follow hoặc authenticity_token trên trang @{clean_user}."}

        try:
            post_resp = self.session.post(
                f"{GH_BASE}/users/follow?target={urllib.parse.quote(clean_user)}",
                headers=self._web_headers(referer=profile_url, is_post=True),
                data={"authenticity_token": token},
                timeout=self.timeout,
                allow_redirects=False,
            )
            self._absorb_response_cookies(post_resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi gửi lệnh Follow GitHub: {exc}"}

        if post_resp.status_code in (200, 204, 302):
            return {"ok": True, "action": "follow", "target": clean_user}
        return {
            "ok": False,
            "rate_limited": post_resp.status_code == 429,
            "error": f"GitHub từ chối lệnh Follow (HTTP {post_resp.status_code}).",
        }

    def star_repo(self, owner: str, repo: str) -> Dict[str, Any]:
        clean_owner = owner.strip().lstrip("@")
        clean_repo = repo.strip()
        if not clean_owner or not clean_repo:
            return {"ok": False, "error": "Đường dẫn repository GitHub không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình GitHub Cookie/Token (nhấn [G] để nhập)."}

        full_name = f"{clean_owner}/{clean_repo}"

        if self._is_token_mode():
            try:
                resp = self.session.put(
                    f"{GH_API_BASE}/user/starred/{urllib.parse.quote(clean_owner)}/{urllib.parse.quote(clean_repo)}",
                    headers=self._api_headers(),
                    timeout=self.timeout,
                )
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi kết nối GitHub API: {exc}"}

            if resp.status_code in (204, 200):
                return {"ok": True, "action": "star", "target": full_name}
            if resp.status_code == 404:
                return {"ok": False, "not_found": True, "error": f"Repository {full_name} không tồn tại hoặc bị ẩn (HTTP 404)."}
            return {
                "ok": False,
                "auth_expired": resp.status_code == 401,
                "rate_limited": resp.status_code in (403, 429) and "rate" in (resp.text or "").lower(),
                "error": f"GitHub API từ chối Star (HTTP {resp.status_code}){self._gh_rate_hint(resp)}: {(resp.text or '')[:160]}",
            }

        repo_url = f"{GH_BASE}/{clean_owner}/{clean_repo}"
        try:
            resp = self.session.get(
                repo_url,
                headers=self._web_headers(referer=f"{GH_BASE}/"),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối GitHub: {exc}"}

        if resp.status_code == 404:
            return {"ok": False, "not_found": True, "error": f"Repository {full_name} không tồn tại (HTTP 404)."}
        if resp.status_code == 429:
            return {"ok": False, "rate_limited": True, "error": "GitHub giới hạn tốc độ (HTTP 429)."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"GitHub trả về HTTP {resp.status_code} khi mở {full_name}."}

        final_url = safe_str(getattr(resp, "url", ""), repo_url)
        if "/login" in final_url or "/sessions" in final_url:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub đã hết hạn (chuyển hướng /login)."}

        html_txt = resp.text or ""
        logged_user = self._extract_logged_user_from_html(html_txt)
        if not logged_user:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub chưa đăng nhập hoặc đã hết hạn."}
        self._cached_login = logged_user

        star_path = f"/{clean_owner}/{clean_repo}/star"
        unstar_path = f"/{clean_owner}/{clean_repo}/unstar"
        token = self._extract_form_token(html_txt, star_path)
        if not token:
            if self._has_form_action(html_txt, unstar_path):
                return {"ok": True, "action": "star", "target": full_name, "already_done": True}
            return {"ok": False, "error": f"Không tìm thấy nút Star hoặc authenticity_token trên {full_name}."}

        try:
            post_resp = self.session.post(
                f"{GH_BASE}{star_path}",
                headers=self._web_headers(referer=repo_url, is_post=True),
                data={"authenticity_token": token, "context": "repository"},
                timeout=self.timeout,
                allow_redirects=False,
            )
            self._absorb_response_cookies(post_resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi gửi lệnh Star GitHub: {exc}"}

        if post_resp.status_code in (200, 204, 302):
            return {"ok": True, "action": "star", "target": full_name}
        return {
            "ok": False,
            "rate_limited": post_resp.status_code == 429,
            "error": f"GitHub từ chối lệnh Star (HTTP {post_resp.status_code}).",
        }

    def fork_repo(self, owner: str, repo: str) -> Dict[str, Any]:
        clean_owner = owner.strip().lstrip("@")
        clean_repo = repo.strip()
        if not clean_owner or not clean_repo:
            return {"ok": False, "error": "Đường dẫn repository GitHub không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình GitHub Cookie/Token (nhấn [G] để nhập)."}

        full_name = f"{clean_owner}/{clean_repo}"
        if self._is_token_mode():
            try:
                resp = self.session.post(
                    f"{GH_API_BASE}/repos/{urllib.parse.quote(clean_owner)}/{urllib.parse.quote(clean_repo)}/forks",
                    headers=self._api_headers(),
                    json={},
                    timeout=self.timeout,
                )
            except Exception as exc:
                return {"ok": False, "error": f"Lỗi kết nối GitHub API: {exc}"}
            if resp.status_code in (200, 201, 202):
                return {"ok": True, "action": "fork", "target": full_name}
            return {
                "ok": False,
                "auth_expired": resp.status_code == 401,
                "rate_limited": resp.status_code in (403, 429) and "rate" in (resp.text or "").lower(),
                "error": f"GitHub API từ chối Fork (HTTP {resp.status_code}){self._gh_rate_hint(resp)}.",
            }

        repo_url = f"{GH_BASE}/{clean_owner}/{clean_repo}"
        try:
            resp = self.session.get(repo_url, headers=self._web_headers(), timeout=self.timeout, allow_redirects=True)
            self._absorb_response_cookies(resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kết nối GitHub: {exc}"}
        if resp.status_code == 404:
            return {"ok": False, "not_found": True, "error": f"Repository {full_name} không tồn tại (HTTP 404)."}
        if resp.status_code != 200:
            return {"ok": False, "error": f"GitHub trả về HTTP {resp.status_code} khi mở {full_name}."}

        final_url = safe_str(getattr(resp, "url", ""), repo_url)
        if "/login" in final_url or "/sessions" in final_url:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub đã hết hạn (chuyển hướng /login)."}

        html_txt = resp.text or ""
        logged_user = self._extract_logged_user_from_html(html_txt)
        if not logged_user:
            return {"ok": False, "auth_expired": True, "error": "Cookie GitHub chưa đăng nhập hoặc đã hết hạn."}
        self._cached_login = logged_user

        fork_path = f"/{clean_owner}/{clean_repo}/forks"
        token = self._extract_form_token(html_txt, fork_path)
        if not token:
            return {"ok": False, "error": f"Không tìm thấy form Fork trên {full_name}."}

        try:
            post_resp = self.session.post(
                f"{GH_BASE}{fork_path}",
                headers=self._web_headers(referer=repo_url, is_post=True),
                data={"authenticity_token": token},
                timeout=self.timeout,
                allow_redirects=False,
            )
            self._absorb_response_cookies(post_resp)
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi gửi lệnh Fork GitHub: {exc}"}

        if post_resp.status_code in (200, 201, 202, 302):
            return {"ok": True, "action": "fork", "target": full_name}
        return {"ok": False, "error": f"GitHub từ chối lệnh Fork (HTTP {post_resp.status_code})."}

    def execute_task(self, action: str, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        owner, repo = extract_github_target(target_url, fallback_target)
        if not owner:
            return {"ok": False, "error": f"Không trích xuất được mục tiêu GitHub từ '{target_url or fallback_target}'."}

        act = (action or "").strip().lower()
        if not act:
            act = "star" if repo else "follow"

        if act == "star":
            if not repo:
                return {"ok": False, "error": f"Nhiệm vụ Star cần link repo (owner/repo), nhận được: '{owner}'."}
            return self.star_repo(owner, repo)
        if act == "fork":
            if not repo:
                return {"ok": False, "error": f"Nhiệm vụ Fork cần link repo (owner/repo), nhận được: '{owner}'."}
            return self.fork_repo(owner, repo)
        if act == "follow":
            return self.follow_user(owner)

        return {"ok": False, "error": f"Chưa hỗ trợ tự động hành động GitHub '{act}'."}


# ============================================================================
# TIKTOK WEB CLIENT (CAMOUFOX ANTI-DETECT PRO)
# ============================================================================

class TikTokWebClient(BaseWebClient):
    """Thực hiện thao tác Theo dõi (Follow) và Thả tim (Like / Digg) trên TikTok Web qua Camoufox."""

    def __init__(
        self,
        cookie: str = "",
        timeout: int = 25,
        headless: bool = True,
        block_media: bool = True,
        proxy: str = "",
        on_cookie_update: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self.headless = headless
        self.block_media = block_media
        self._on_cookie_update = on_cookie_update
        self._cm = None
        self._browser = None
        self._context = None
        self._page = None
        self._cookies_loaded = False
        atexit.register(self.close)

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._cookies_loaded = False
        if self._context is not None:
            try:
                self._context.clear_cookies()
                self._inject_cookies_to_context()
            except Exception:
                self.close()

    def set_headless(self, headless: bool) -> None:
        if self.headless != headless:
            self.headless = headless
            self.close()

    def set_block_media(self, block_media: bool) -> None:
        if self.block_media != block_media:
            self.block_media = block_media
            self.close()

    def set_proxy(self, proxy: str) -> None:
        new_p = (proxy or "").strip()
        if new_p != self.proxy:
            super().set_proxy(new_p)
            self.close()

    @property
    def is_configured(self) -> bool:
        c = parse_cookie_header(self.cookie)
        return bool(self.cookie and (c.get("sessionid") or c.get("sessionid_ss") or c.get("sid_tt")))

    def get_logged_in_uid(self) -> str:
        c = parse_cookie_header(self.cookie)
        return c.get("uid_tt") or c.get("uid_tt_ss") or ""

    def close(self) -> None:
        for obj, method in (
            (self._page, "close"),
            (self._context, "close"),
            (self._browser, "close"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass
        self._page = None
        self._context = None
        self._browser = None
        self._cm = None
        self._cookies_loaded = False

    def verify_auth(self) -> Dict[str, Any]:
        if not USING_CAMOUFOX:
            return {"ok": False, "detail": "Thiếu Camoufox (pip install -U camoufox[geoip] && camoufox fetch)"}
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình TikTok Cookie (cần sessionid / sessionid_ss / sid_tt)"}
        c = parse_cookie_header(self.cookie)
        uid = self.get_logged_in_uid() or "-"
        keys_found = [k for k in ("sessionid", "sessionid_ss", "sid_tt", "tt_csrf_token", "msToken") if c.get(k)]
        mode = "Headless" if self.headless else "Hiển thị cửa sổ"
        return {
            "ok": True,
            "detail": f"Sẵn sàng ({mode}, uid_tt: {uid}, keys: {', '.join(keys_found)})",
        }

    def _build_playwright_cookies(self) -> List[Dict[str, Any]]:
        raw_map = parse_cookie_header(self.cookie)
        pw_cookies: List[Dict[str, Any]] = []
        http_only_names = {"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "uid_tt_ss", "sid_guard"}
        lax_names = {"tt_csrf_token", "tt_chain_token", "s_v_web_id"}

        for k, v in raw_map.items():
            name = (k or "").strip()
            if not name or v is None:
                continue
            val = str(v).strip()
            if not val or val.lower() == "deleted":
                continue

            entry: Dict[str, Any] = {
                "name": name,
                "value": val,
                "secure": True,
                "httpOnly": name in http_only_names,
                "sameSite": "Lax" if name in lax_names else "None",
            }
            if name.startswith("__Host-"):
                entry["url"] = f"{TT_BASE}/"
            else:
                entry["domain"] = ".tiktok.com"
                entry["path"] = "/"
            pw_cookies.append(entry)
        return pw_cookies

    def _inject_cookies_to_context(self) -> None:
        if self._context is None or not self.cookie:
            return
        pw_cookies = self._build_playwright_cookies()
        if not pw_cookies:
            return
        try:
            self._context.add_cookies(pw_cookies)
            self._cookies_loaded = True
            return
        except Exception:
            pass
        loaded_any = False
        for ck in pw_cookies:
            try:
                self._context.add_cookies([ck])
                loaded_any = True
            except Exception:
                continue
        self._cookies_loaded = loaded_any

    def _setup_media_blocking(self) -> None:
        if not self.block_media or self._context is None:
            return

        def _route_handler(route: Any) -> None:
            try:
                req = route.request
                if getattr(req, "resource_type", "") == "media":
                    route.abort()
                    return
                route.continue_()
            except Exception:
                try:
                    route.continue_()
                except Exception:
                    pass

        try:
            self._context.route("**/*", _route_handler)
        except Exception:
            pass

    def _ensure_browser(self, force_recreate: bool = False) -> Tuple[bool, str]:
        if not USING_CAMOUFOX or Camoufox is None:
            return False, (
                "Chưa cài đặt thư viện Camoufox. Hãy chạy lệnh: "
                "pip install -U camoufox[geoip] && camoufox fetch"
            )

        try:
            if not force_recreate and self._page is not None and not self._page.is_closed():
                if not self._cookies_loaded:
                    self._inject_cookies_to_context()
                return True, ""

            self.close()
            media_note = ", block_media=True" if self.block_media else ""
            print(
                f"  {C.CYAN}[CAMOUFOX]{C.RESET} Đang khởi động trình duyệt chống phát hiện "
                f"(headless={self.headless}{media_note})..."
            )
            cam_kwargs: Dict[str, Any] = {
                "headless": self.headless,
                "humanize": True,
                "geoip": True,
                "locale": "vi-VN",
            }
            pw_proxy = parse_proxy_for_playwright(self.proxy)
            if pw_proxy:
                cam_kwargs["proxy"] = pw_proxy

            self._cm = Camoufox(**cam_kwargs)
            self._browser = self._cm.__enter__()
            self._context = self._browser.new_context(
                viewport={"width": 1366, "height": 768},
                locale="vi-VN",
            )
            self._setup_media_blocking()
            self._inject_cookies_to_context()
            self._page = self._context.new_page()
            self._page.set_default_timeout(self.timeout * 1000)
            return True, ""
        except Exception as exc:
            self.close()
            return False, f"Lỗi khởi động Camoufox: {exc}"

    def _sync_refreshed_cookies_from_browser(self) -> None:
        if self._context is None:
            return
        try:
            current = parse_cookie_header(self.cookie)
            changed = False
            for c in self._context.cookies([TT_BASE]):
                name = c.get("name")
                val = c.get("value")
                if name and val and current.get(name) != val:
                    current[name] = val
                    changed = True
            if changed:
                self.cookie = "; ".join(f"{k}={v}" for k, v in current.items())
                if self._on_cookie_update:
                    try:
                        self._on_cookie_update(self.cookie)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _is_already_followed_text(txt: str) -> bool:
        low = (txt or "").strip().lower()
        return any(
            kw in low
            for kw in ("following", "đang follow", "đang theo dõi", "friends", "bạn bè", "requested", "đã yêu cầu")
        )

    @staticmethod
    def _dismiss_common_overlays(page: Any) -> None:
        dismiss_selectors = [
            'button:has-text("Decline optional cookies")',
            'button:has-text("Accept all")',
            'button:has-text("Not now")',
            'button:has-text("Để sau")',
            'button[aria-label="Close"]',
            '[data-e2e="modal-close-inner-button"]',
        ]
        for sel in dismiss_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=1500)
                    page.wait_for_timeout(200)
            except Exception:
                pass

    @staticmethod
    def _detect_captcha(page: Any) -> bool:
        captcha_selectors = (
            ".captcha_verify_container",
            "#captcha-verify-image",
            ".secsdk-captcha-drag-wrapper",
            "#tiktok-verify-ele",
            '[id*="captcha"]',
        )
        for sel in captcha_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                pass
        try:
            body = (page.inner_text("body", timeout=2500) or "")[:1500].lower()
            if any(
                kw in body
                for kw in (
                    "verify to continue",
                    "drag the slider",
                    "kéo thanh trượt",
                    "xác minh để tiếp tục",
                    "select 2 objects",
                    "chọn 2 vật thể",
                )
            ):
                return True
        except Exception:
            pass
        return False

    def _wait_if_captcha(self, page: Any, context_label: str) -> Tuple[bool, str]:
        if not self._detect_captcha(page):
            return True, ""
        if self.headless:
            return False, (
                f"Phát hiện Captcha TikTok khi {context_label} (chế độ Headless không giải tay được — "
                f"hãy chạy với --tt-show-browser hoặc bật hiển thị cửa sổ ở [T])."
            )
        print(
            f"  {C.YELLOW}[CAPTCHA]{C.RESET} Phát hiện Captcha TikTok khi {context_label}! "
            f"Hãy giải trực tiếp trên cửa sổ Camoufox (chờ tối đa 45s)..."
        )
        deadline = time.time() + 45.0
        while time.time() < deadline:
            if not self._detect_captcha(page):
                print(f"  {C.GREEN}[✓] Đã vượt qua Captcha! Tiếp tục thực hiện...{C.RESET}")
                page.wait_for_timeout(800)
                return True, ""
            page.wait_for_timeout(1000)
        return False, f"Hết thời gian chờ giải Captcha khi {context_label}."

    @staticmethod
    def _wait_for_first_locator(page: Any, selectors: List[str], wait_sec: float = 8.5) -> Any:
        deadline = time.time() + max(1.0, wait_sec)
        while time.time() < deadline:
            for sel in selectors:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        return loc
                except Exception:
                    pass
            page.wait_for_timeout(300)
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    return loc
            except Exception:
                pass
        return None

    @staticmethod
    def _is_browser_closed_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(k in msg for k in ("target closed", "browser has been closed", "context closed", "page closed"))

    def _safe_goto(self, page: Any, url: str) -> None:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
        except Exception as exc:
            if self._is_browser_closed_error(exc):
                raise
            page.wait_for_timeout(1000)
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)

    def _camoufox_follow_username(self, clean_user: str, retry_after_crash: bool = True) -> Dict[str, Any]:
        ok_b, err_b = self._ensure_browser()
        if not ok_b:
            return {"ok": False, "error": err_b}

        page = self._page
        profile_url = f"{TT_BASE}/@{clean_user}"
        api_capture: Dict[str, Any] = {}

        def _on_response(resp: Any) -> None:
            try:
                if "/api/commit/follow/user" in resp.url and resp.request.method == "POST":
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(resp.url).query)
                    act_type = (qs.get("action_type") or ["1"])[0]
                    if act_type != "1":
                        return
                    api_capture["status"] = resp.status
                    txt = resp.text()
                    if txt:
                        api_capture["json"] = json.loads(txt)
            except Exception:
                pass

        page.on("response", _on_response)
        try:
            self._safe_goto(page, profile_url)
            page.wait_for_timeout(random.randint(1800, 2600))

            if "/login" in (page.url or ""):
                return {
                    "ok": False,
                    "auth_expired": True,
                    "error": "Cookie TikTok đã hết hạn (Camoufox bị chuyển hướng về trang /login).",
                }

            ok_cap, cap_err = self._wait_if_captcha(page, f"Follow @{clean_user}")
            if not ok_cap:
                return {"ok": False, "captcha": True, "error": cap_err}

            self._dismiss_common_overlays(page)

            body_text = ""
            try:
                body_text = (page.inner_text("body", timeout=4000) or "")[:1400].lower()
            except Exception:
                pass
            if (
                "couldn't find this account" in body_text
                or "không thể tìm thấy tài khoản này" in body_text
                or "account is banned" in body_text
            ):
                return {"ok": False, "not_found": True, "error": f"Tài khoản TikTok @{clean_user} không tồn tại hoặc đã bị khóa."}

            target_uid = ""
            try:
                target_uid = page.evaluate(
                    """() => {
                        const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
                        if (!el) return '';
                        try {
                            const j = JSON.parse(el.textContent || '{}');
                            const u = j?.__DEFAULT_SCOPE__?.['webapp.user-detail']?.userInfo?.user;
                            return u?.id || '';
                        } catch (e) { return ''; }
                    }"""
                ) or ""
            except Exception:
                pass

            btn_selectors = [
                'button[data-e2e="follow-button"]',
                '[data-e2e="follow-button"]',
                'button[data-e2e="user-follow"]',
                'main button:has-text("Follow")',
                'main button:has-text("Theo dõi")',
            ]
            follow_btn = self._wait_for_first_locator(page, btn_selectors, wait_sec=8.5)
            if follow_btn is None:
                if self._detect_captcha(page):
                    return {"ok": False, "captcha": True, "error": f"Dính Captcha TikTok khi mở @{clean_user}."}
                return {
                    "ok": False,
                    "error": f"Không tìm thấy nút Follow trên trang @{clean_user} (giao diện chưa tải xong hoặc bị chặn).",
                }

            btn_label = ""
            try:
                btn_label = (follow_btn.inner_text(timeout=2500) or "").strip()
            except Exception:
                pass

            if self._is_already_followed_text(btn_label):
                self._sync_refreshed_cookies_from_browser()
                return {
                    "ok": True,
                    "action": "follow",
                    "username": clean_user,
                    "target_user_id": target_uid or "-",
                    "follow_status": 1,
                    "via": "camoufox (already_following)",
                }

            for attempt in range(1, 3):
                if attempt == 2:
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                        self._dismiss_common_overlays(page)
                    except Exception:
                        pass

                try:
                    follow_btn.scroll_into_view_if_needed()
                    page.wait_for_timeout(random.randint(300, 600))
                    if attempt == 1:
                        follow_btn.click()
                    else:
                        follow_btn.click(force=True)
                except Exception:
                    try:
                        follow_btn.evaluate("el => el.click()")
                    except Exception:
                        pass

                deadline = time.time() + (5.5 if attempt == 1 else 6.5)
                while time.time() < deadline:
                    if "json" in api_capture:
                        break
                    try:
                        cur_txt = (follow_btn.inner_text(timeout=1500) or "").strip()
                        if self._is_already_followed_text(cur_txt):
                            break
                    except Exception:
                        pass
                    page.wait_for_timeout(300)

                if "json" in api_capture:
                    break
                try:
                    if self._is_already_followed_text((follow_btn.inner_text(timeout=1500) or "").strip()):
                        break
                except Exception:
                    pass

            self._sync_refreshed_cookies_from_browser()

            if "json" in api_capture:
                j_res = api_capture["json"]
                st_code = j_res.get("status_code") if "status_code" in j_res else j_res.get("statusCode", -1)
                if safe_int(st_code, -1) == 0:
                    return {
                        "ok": True,
                        "action": "follow",
                        "username": clean_user,
                        "target_user_id": target_uid or "-",
                        "follow_status": safe_int(j_res.get("follow_status"), 1),
                        "via": "camoufox",
                    }
                err_msg = safe_str(j_res.get("status_msg") or j_res.get("message"), f"status_code={st_code}")
                is_rl = safe_int(st_code, 0) in (2483, 10000, 10202) or "too fast" in err_msg.lower()
                return {
                    "ok": False,
                    "rate_limited": is_rl,
                    "error": f"TikTok từ chối Follow qua Camoufox: {err_msg}",
                }

            try:
                final_lbl = (follow_btn.inner_text(timeout=1500) or "").strip()
                if self._is_already_followed_text(final_lbl):
                    return {
                        "ok": True,
                        "action": "follow",
                        "username": clean_user,
                        "target_user_id": target_uid or "-",
                        "follow_status": 1,
                        "via": "camoufox",
                    }
            except Exception:
                pass

            if self._detect_captcha(page):
                return {"ok": False, "captcha": True, "error": f"TikTok bật Captcha sau khi bấm Follow @{clean_user}."}

            return {
                "ok": False,
                "error": f"Đã click Follow @{clean_user} nhưng TikTok chưa xác nhận (có thể bị giới hạn thao tác).",
            }
        except Exception as exc:
            if retry_after_crash and self._is_browser_closed_error(exc):
                print(f"  {C.YELLOW}[CAMOUFOX]{C.RESET} Trình duyệt bị đóng bất ngờ -> Tự khởi động lại 1 lần...")
                self.close()
                return self._camoufox_follow_username(clean_user, retry_after_crash=False)
            return {"ok": False, "error": f"Lỗi Camoufox khi Follow @{clean_user}: {exc}"}
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

    def _camoufox_like_video(
        self,
        target_url: str,
        fallback_target: str = "",
        retry_after_crash: bool = True,
    ) -> Dict[str, Any]:
        ok_b, err_b = self._ensure_browser()
        if not ok_b:
            return {"ok": False, "error": err_b}

        raw_url = target_url.strip() if target_url.strip().startswith("http") else fallback_target.strip()
        vid = extract_tiktok_video_id(target_url, fallback_target)
        if not raw_url.startswith("http"):
            if not vid:
                return {"ok": False, "error": f"Không trích xuất được URL/ID video TikTok từ '{target_url or fallback_target}'."}
            raw_url = f"{TT_BASE}/@_/video/{vid}"

        page = self._page
        api_capture: Dict[str, Any] = {}
        resolved_vid_ref: Dict[str, str] = {"vid": vid}

        def _on_response(resp: Any) -> None:
            try:
                if "/api/commit/item/digg" in resp.url and resp.request.method == "POST":
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(resp.url).query)
                    digg_type = (qs.get("type") or [""])[0]
                    aweme_id = (qs.get("aweme_id") or [""])[0]

                    post_data = resp.request.post_data or ""
                    if post_data:
                        if post_data.strip().startswith("{"):
                            try:
                                pj = json.loads(post_data)
                                if not digg_type and pj.get("type") is not None:
                                    digg_type = str(pj.get("type"))
                                if not aweme_id and pj.get("aweme_id"):
                                    aweme_id = str(pj.get("aweme_id"))
                            except Exception:
                                pass
                        else:
                            post_qs = urllib.parse.parse_qs(post_data)
                            if not digg_type:
                                digg_type = (post_qs.get("type") or ["1"])[0]
                            if not aweme_id:
                                aweme_id = (post_qs.get("aweme_id") or [""])[0]

                    if digg_type and digg_type != "1":
                        return
                    expected = resolved_vid_ref.get("vid") or ""
                    if expected and aweme_id and aweme_id != expected:
                        return
                    api_capture["status"] = resp.status
                    txt = resp.text()
                    if txt:
                        api_capture["json"] = json.loads(txt)
            except Exception:
                pass

        page.on("response", _on_response)
        try:
            self._safe_goto(page, raw_url)
            page.wait_for_timeout(random.randint(2200, 3200))

            if "/login" in (page.url or ""):
                return {
                    "ok": False,
                    "auth_expired": True,
                    "error": "Cookie TikTok đã hết hạn (Camoufox bị chuyển hướng về trang /login).",
                }

            ok_cap, cap_err = self._wait_if_captcha(page, f"Like video {vid or raw_url}")
            if not ok_cap:
                return {"ok": False, "captcha": True, "error": cap_err}

            self._dismiss_common_overlays(page)

            resolved_vid = extract_tiktok_video_id(page.url or "", vid) or vid or raw_url
            if re.match(r"^\d{15,22}$", resolved_vid):
                resolved_vid_ref["vid"] = resolved_vid

            body_text = ""
            try:
                body_text = (page.inner_text("body", timeout=3500) or "")[:1200].lower()
            except Exception:
                pass
            if any(
                kw in body_text
                for kw in (
                    "video currently unavailable",
                    "video hiện không khả dụng",
                    "content unavailable",
                    "couldn't find this video",
                )
            ):
                return {"ok": False, "not_found": True, "error": f"Video TikTok ({resolved_vid}) không khả dụng hoặc đã bị xóa."}

            like_selectors = [
                'button:has([data-e2e="like-icon"])',
                'button:has([data-e2e="browse-like-icon"])',
                '[data-e2e="like-button"]',
                'button[aria-label*="Like video"]',
                'button[aria-label*="Thích video"]',
                '[data-e2e="like-icon"]',
                '[data-e2e="browse-like-icon"]',
            ]
            like_el = self._wait_for_first_locator(page, like_selectors, wait_sec=8.5)
            if like_el is None:
                if self._detect_captcha(page):
                    return {"ok": False, "captcha": True, "error": f"Dính Captcha TikTok khi mở video {resolved_vid}."}
                return {"ok": False, "error": f"Không tìm thấy nút Like trên video TikTok ({resolved_vid})."}

            def _check_is_liked(el: Any) -> bool:
                try:
                    return bool(
                        el.evaluate(
                            """(node) => {
                                const btn = node.closest('button') || node;
                                if (btn.getAttribute('aria-pressed') === 'true') return true;
                                const lbl = (btn.getAttribute('aria-label') || '').toLowerCase();
                                if (lbl.includes('unlike') || lbl.includes('bỏ thích')) return true;
                                return false;
                            }"""
                        )
                    )
                except Exception:
                    return False

            if _check_is_liked(like_el):
                self._sync_refreshed_cookies_from_browser()
                return {"ok": True, "action": "like", "target": resolved_vid, "via": "camoufox (already_liked)"}

            for attempt in range(1, 4):
                if attempt == 1:
                    try:
                        like_el.scroll_into_view_if_needed()
                        page.wait_for_timeout(random.randint(350, 650))
                        like_el.click()
                    except Exception:
                        try:
                            like_el.evaluate("node => (node.closest('button') || node).click()")
                        except Exception:
                            pass
                elif attempt == 2:
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                        self._dismiss_common_overlays(page)
                        like_el.click(force=True)
                    except Exception:
                        try:
                            like_el.evaluate("node => (node.closest('button') || node).click()")
                        except Exception:
                            pass
                else:
                    try:
                        page.keyboard.press("l")
                    except Exception:
                        pass

                deadline = time.time() + (4.5 if attempt < 3 else 5.0)
                while time.time() < deadline:
                    if "json" in api_capture or _check_is_liked(like_el):
                        break
                    page.wait_for_timeout(300)

                if "json" in api_capture or _check_is_liked(like_el):
                    break

            self._sync_refreshed_cookies_from_browser()

            if "json" in api_capture:
                j_res = api_capture["json"]
                st_code = j_res.get("status_code") if "status_code" in j_res else j_res.get("statusCode", -1)
                if safe_int(st_code, -1) == 0:
                    return {"ok": True, "action": "like", "target": resolved_vid, "via": "camoufox"}
                err_msg = safe_str(j_res.get("status_msg") or j_res.get("message"), f"status_code={st_code}")
                is_rl = safe_int(st_code, 0) in (2483, 10000, 10202) or "too fast" in err_msg.lower()
                return {
                    "ok": False,
                    "rate_limited": is_rl,
                    "error": f"TikTok từ chối Like qua Camoufox: {err_msg}",
                }

            if _check_is_liked(like_el):
                return {"ok": True, "action": "like", "target": resolved_vid, "via": "camoufox"}

            if self._detect_captcha(page):
                return {"ok": False, "captcha": True, "error": f"TikTok bật Captcha khi thả tim video {resolved_vid}."}

            return {
                "ok": False,
                "error": f"Đã thao tác Like video {resolved_vid} nhưng TikTok chưa xác nhận (có thể bị giới hạn thao tác).",
            }
        except Exception as exc:
            if retry_after_crash and self._is_browser_closed_error(exc):
                print(f"  {C.YELLOW}[CAMOUFOX]{C.RESET} Trình duyệt bị đóng bất ngờ -> Tự khởi động lại 1 lần...")
                self.close()
                return self._camoufox_like_video(target_url, fallback_target, retry_after_crash=False)
            return {"ok": False, "error": f"Lỗi Camoufox khi Like video: {exc}"}
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

    def follow_username(self, username: str) -> Dict[str, Any]:
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return {"ok": False, "error": "Username TikTok mục tiêu không hợp lệ."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình TikTok Cookie (nhấn [T] để nhập sessionid)."}
        return self._camoufox_follow_username(clean_user)

    def like_video(self, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình TikTok Cookie (nhấn [T] để nhập sessionid)."}
        return self._camoufox_like_video(target_url, fallback_target)

    def execute_task(self, action: str, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        act = (action or "").strip().lower()
        if not act:
            act = "like" if (extract_tiktok_video_id(target_url, fallback_target) or is_tiktok_short_url(target_url)) else "follow"

        if act in ("like", "digg"):
            return self.like_video(target_url, fallback_target)
        if act == "follow":
            tt_user = extract_tiktok_username(target_url, fallback_target)
            if not tt_user:
                return {"ok": False, "error": f"Không trích xuất được username TikTok từ '{target_url or fallback_target}'."}
            return self.follow_username(tt_user)

        return {"ok": False, "error": f"Chưa hỗ trợ tự động hành động TikTok '{act}'."}


# ============================================================================
# LINKEDIN WEB CLIENT (HYBRID VOYAGER API + CAMOUFOX + AUTO-SCREENSHOT v15)
# ============================================================================

class LinkedInWebClient(BaseWebClient):
    """
    Thực hiện thao tác Theo dõi (Follow) trên LinkedIn (Company / School / Profile)
    và tự động chụp ảnh minh chứng (.png) để nộp lên PR.SOCIAL (pool manual,
    api_check_enabled=0 -> pending_review).
    v16: Tắt HTTP/3 & IPv6 + ignore_https_errors + retry cấu hình (mặc định 10) chống NS_ERROR_NET_RESET.
    """

    def __init__(
        self,
        cookie: str = "",
        timeout: int = 25,
        headless: bool = True,
        block_media: bool = True,
        proxy: str = "",
        nav_retries: int = 10,
        on_cookie_update: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self.headless = headless
        self.block_media = block_media
        self.nav_retries = max(1, min(30, safe_int(nav_retries, 10)))
        self._on_cookie_update = on_cookie_update
        self._cm = None
        self._browser = None
        self._context = None
        self._page = None
        self._cookies_loaded = False
        self._company_id_cache: Dict[str, str] = {}
        atexit.register(self.close)

    def set_cookie(self, cookie: str) -> None:
        self.cookie = (cookie or "").strip()
        self._cookies_loaded = False
        if self._context is not None:
            try:
                self._context.clear_cookies()
                self._inject_cookies_to_context()
            except Exception:
                self.close()

    def set_headless(self, headless: bool) -> None:
        if self.headless != headless:
            self.headless = headless
            self.close()

    def set_block_media(self, block_media: bool) -> None:
        if self.block_media != block_media:
            self.block_media = block_media
            self.close()

    def set_proxy(self, proxy: str) -> None:
        new_p = (proxy or "").strip()
        if new_p != self.proxy:
            super().set_proxy(new_p)
            self.close()

    @property
    def is_configured(self) -> bool:
        c = parse_cookie_header(self.cookie)
        return bool(self.cookie and c.get("li_at"))

    def _csrf_token(self) -> str:
        c = parse_cookie_header(self.cookie)
        return c.get("JSESSIONID", "").strip().strip('"').strip("'")

    def get_logged_in_hint(self) -> str:
        c = parse_cookie_header(self.cookie)
        if not c.get("li_at"):
            return ""
        return "li_at+JSESSIONID" if self._csrf_token() else "li_at"

    def close(self) -> None:
        for obj, method in (
            (self._page, "close"),
            (self._context, "close"),
            (self._browser, "close"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass
        self._page = None
        self._context = None
        self._browser = None
        self._cm = None
        self._cookies_loaded = False

    def _voyager_headers(self, referer: str = f"{LI_BASE}/feed/", is_post: bool = False) -> Dict[str, str]:
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept": "application/vnd.linkedin.normalized+json+2.1",
            "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": referer,
            "Origin": LI_BASE,
            "csrf-token": self._csrf_token(),
            "x-li-lang": "vi_VN",
            "x-restli-protocol-version": "2.0.0",
        }
        if not USING_CURL_CFFI:
            h["Accept-Encoding"] = "gzip, deflate"
        if self.cookie:
            h["Cookie"] = self.cookie
        if is_post:
            h["Content-Type"] = "application/json"
        return h

    def verify_auth(self) -> Dict[str, Any]:
        """Kiểm tra nhanh tình trạng LinkedIn Cookie (li_at / JSESSIONID) và Camoufox."""
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình LinkedIn Cookie (cần li_at)"}
        mode = "Headless" if self.headless else "Hiển thị cửa sổ"
        cam_note = f"Camoufox/{mode}" if USING_CAMOUFOX else "Thiếu Camoufox (chỉ HTTP)"
        try:
            csrf = self._csrf_token()
            if csrf:
                r = self.session.get(
                    f"{LI_BASE}/voyager/api/me",
                    headers=self._voyager_headers(),
                    timeout=min(self.timeout, 15),
                )
                self._absorb_response_cookies(r)
                if r.status_code == 200:
                    pub = ""
                    try:
                        j = r.json()
                        for inc in j.get("included") or []:
                            if isinstance(inc, dict) and inc.get("publicIdentifier"):
                                pub = safe_str(inc.get("publicIdentifier"), "")
                                break
                        if not pub:
                            mini = (j.get("data") or {}).get("miniProfile") or {}
                            pub = safe_str(mini.get("publicIdentifier"), "")
                    except Exception:
                        pass
                    who = f"@{pub}" if pub else "Đã đăng nhập"
                    return {"ok": True, "detail": f"Hợp lệ ({who}, {cam_note})"}
                if r.status_code in (401, 403):
                    return {"ok": False, "auth_expired": True, "detail": f"Cookie LinkedIn hết hạn (HTTP {r.status_code})"}
                if r.status_code == 429:
                    return {"ok": False, "rate_limited": True, "detail": "LinkedIn đang giới hạn tốc độ (HTTP 429)"}

            r_feed = self.session.get(
                f"{LI_BASE}/feed/",
                headers={
                    "User-Agent": DEFAULT_UA,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Cookie": self.cookie,
                },
                timeout=min(self.timeout, 15),
                allow_redirects=True,
            )
            self._absorb_response_cookies(r_feed)
            f_url = safe_str(getattr(r_feed, "url", ""), "").lower()
            if any(k in f_url for k in ("/login", "/uas/login", "/authwall", "/checkpoint")):
                return {"ok": False, "auth_expired": True, "detail": "Cookie LinkedIn đã hết hạn hoặc bị checkpoint"}
            if r_feed.status_code == 200:
                return {"ok": True, "detail": f"Hợp lệ ({cam_note})"}
            return {"ok": False, "detail": f"LinkedIn trả về HTTP {r_feed.status_code}"}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối LinkedIn: {exc}"}

    def _http_resolve_company_id(self, slug: str) -> str:
        key = slug.lower()
        if slug.isdigit():
            return slug
        if key in self._company_id_cache:
            return self._company_id_cache[key]

        csrf = self._csrf_token()
        if csrf:
            try:
                q_url = (
                    f"{LI_BASE}/voyager/api/graphql?includeWebMetadata=true"
                    f"&variables=(universalName:{urllib.parse.quote(slug)})"
                    f"&queryId=voyagerOrganizationDashCompanies.50f666f3d32d9d8278888e7f306bf195"
                )
                r = self.session.get(
                    q_url,
                    headers=self._voyager_headers(referer=f"{LI_BASE}/company/{slug}/"),
                    timeout=min(self.timeout, 15),
                )
                if r.status_code == 200:
                    m = re.search(r"urn:li:(?:fsd_company|company):(\d+)", r.text or "")
                    if m:
                        self._company_id_cache[key] = m.group(1)
                        return m.group(1)
            except Exception:
                pass

        try:
            r_html = self.session.get(
                f"{LI_BASE}/company/{urllib.parse.quote(slug)}/",
                headers={
                    "User-Agent": DEFAULT_UA,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Cookie": self.cookie,
                },
                timeout=min(self.timeout, 15),
                allow_redirects=True,
            )
            if r_html.status_code == 200:
                m = re.search(r"urn:li:(?:fsd_company|company):(\d+)", r_html.text or "")
                if m:
                    self._company_id_cache[key] = m.group(1)
                    return m.group(1)
        except Exception:
            pass
        return ""

    def _http_follow_company(self, slug: str) -> Dict[str, Any]:
        if not self._csrf_token():
            return {"ok": False, "error": "Thiếu JSESSIONID trong LinkedIn Cookie để gọi Voyager HTTP API."}
        cid = self._http_resolve_company_id(slug)
        if not cid:
            return {"ok": False, "error": f"Không lấy được company ID LinkedIn của '{slug}'."}
        urn = f"urn:li:fsd_followingState:urn:li:fsd_company:{cid}"
        try:
            resp = self.session.post(
                f"{LI_BASE}/voyager/api/feed/dash/followingStates/{urllib.parse.quote(urn, safe=':')}",
                headers=self._voyager_headers(referer=f"{LI_BASE}/company/{slug}/", is_post=True),
                json={"patch": {"$set": {"following": True}}},
                timeout=self.timeout,
            )
            self._absorb_response_cookies(resp)
            if resp.status_code in (200, 201, 204):
                return {
                    "ok": True,
                    "action": "follow",
                    "target": slug,
                    "company_id": cid,
                    "via": "voyager_http",
                }
            if resp.status_code in (401, 403):
                return {"ok": False, "auth_expired": True, "error": f"Cookie LinkedIn hết hạn (HTTP {resp.status_code})."}
            if resp.status_code == 429:
                return {"ok": False, "rate_limited": True, "error": "LinkedIn giới hạn tốc độ (HTTP 429)."}
            return {"ok": False, "error": f"LinkedIn Voyager trả về HTTP {resp.status_code}: {(resp.text or '')[:160]}"}
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi gọi LinkedIn Voyager Follow: {exc}"}

    def _build_playwright_cookies(self) -> List[Dict[str, Any]]:
        raw_map = parse_cookie_header(self.cookie)
        pw_cookies: List[Dict[str, Any]] = []
        http_only_names = {"li_at", "li_rm", "bscookie", "liap"}
        lax_names = {"JSESSIONID", "lang", "li_gc", "lidc", "bcookie"}

        for k, v in raw_map.items():
            name = (k or "").strip()
            if not name or v is None:
                continue
            val = str(v).strip()
            if not val or val.lower() == "deleted":
                continue

            entry: Dict[str, Any] = {
                "name": name,
                "value": val,
                "secure": True,
                "httpOnly": name in http_only_names,
                "sameSite": "Lax" if name in lax_names else "None",
            }
            if name.startswith("__Host-"):
                entry["url"] = f"{LI_BASE}/"
            else:
                entry["domain"] = ".linkedin.com"
                entry["path"] = "/"
            pw_cookies.append(entry)
        return pw_cookies

    def _inject_cookies_to_context(self) -> None:
        if self._context is None or not self.cookie:
            return
        pw_cookies = self._build_playwright_cookies()
        if not pw_cookies:
            return
        try:
            self._context.add_cookies(pw_cookies)
            self._cookies_loaded = True
            return
        except Exception:
            pass
        loaded_any = False
        for ck in pw_cookies:
            try:
                self._context.add_cookies([ck])
                loaded_any = True
            except Exception:
                continue
        self._cookies_loaded = loaded_any

    def _setup_media_blocking(self) -> None:
        if not self.block_media or self._context is None:
            return

        def _route_handler(route: Any) -> None:
            try:
                if getattr(route.request, "resource_type", "") == "media":
                    route.abort()
                    return
                route.continue_()
            except Exception:
                try:
                    route.continue_()
                except Exception:
                    pass

        try:
            self._context.route("**/*", _route_handler)
        except Exception:
            pass

    def _ensure_browser(self, force_recreate: bool = False) -> Tuple[bool, str]:
        if not USING_CAMOUFOX or Camoufox is None:
            return False, "Chưa cài đặt Camoufox (pip install -U camoufox[geoip] && camoufox fetch)"
        try:
            if not force_recreate and self._page is not None and not self._page.is_closed():
                if not self._cookies_loaded:
                    self._inject_cookies_to_context()
                return True, ""

            self.close()
            print(
                f"  {C.CYAN}[CAMOUFOX-LI]{C.RESET} Đang khởi động trình duyệt cho LinkedIn "
                f"(headless={self.headless})..."
            )
            li_prefs = {
                "network.http.http3.enabled": False,
                "network.http.http3.enable": False,
                "network.dns.disableIPv6": True,
                "security.OCSP.enabled": 0,
            }
            cam_kwargs: Dict[str, Any] = {
                "headless": self.headless,
                "humanize": True,
                "geoip": True,
                "locale": "vi-VN",
                "firefox_user_prefs": li_prefs,
            }
            pw_proxy = parse_proxy_for_playwright(self.proxy)
            if pw_proxy:
                cam_kwargs["proxy"] = pw_proxy

            try:
                self._cm = Camoufox(**cam_kwargs)
                self._browser = self._cm.__enter__()
            except TypeError:
                cam_kwargs.pop("firefox_user_prefs", None)
                self._cm = Camoufox(**cam_kwargs)
                self._browser = self._cm.__enter__()

            self._context = self._browser.new_context(
                viewport={"width": 1366, "height": 840},
                locale="vi-VN",
                ignore_https_errors=True,
            )
            self._setup_media_blocking()
            self._inject_cookies_to_context()
            self._page = self._context.new_page()
            self._page.set_default_timeout(self.timeout * 1000)
            return True, ""
        except Exception as exc:
            self.close()
            return False, f"Lỗi khởi động Camoufox LinkedIn: {exc}"

    def _sync_refreshed_cookies_from_browser(self) -> None:
        if self._context is None:
            return
        try:
            current = parse_cookie_header(self.cookie)
            changed = False
            for c in self._context.cookies([LI_BASE]):
                name = c.get("name")
                val = c.get("value")
                if name and val and current.get(name) != val:
                    current[name] = val
                    changed = True
            if changed:
                self.cookie = "; ".join(f"{k}={v}" for k, v in current.items())
                if self._on_cookie_update:
                    try:
                        self._on_cookie_update(self.cookie)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _detect_captcha_or_checkpoint(page: Any) -> bool:
        cur_url = (page.url or "").lower()
        if "/checkpoint/challenge" in cur_url or "/checkpoint/lg/" in cur_url:
            return True
        for sel in ('iframe[src*="recaptcha"]', '#captcha-internal', '.checkpoint-challenge'):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                pass
        return False

    def _wait_if_captcha(self, page: Any, label: str) -> Tuple[bool, str]:
        if not self._detect_captcha_or_checkpoint(page):
            return True, ""
        if self.headless:
            return False, (
                f"LinkedIn yêu cầu xác minh/Captcha khi {label} (chế độ Headless không giải tay được — "
                f"hãy dùng --li-show-browser hoặc tắt Headless trong [L])."
            )
        print(
            f"  {C.YELLOW}[CAPTCHA-LI]{C.RESET} LinkedIn yêu cầu xác minh khi {label}! "
            f"Hãy giải trực tiếp trên cửa sổ Camoufox (chờ tối đa 45s)..."
        )
        deadline = time.time() + 45.0
        while time.time() < deadline:
            if not self._detect_captcha_or_checkpoint(page):
                print(f"  {C.GREEN}[✓] Đã vượt qua xác minh LinkedIn!{C.RESET}")
                page.wait_for_timeout(1000)
                return True, ""
            page.wait_for_timeout(1000)
        return False, f"Hết thời gian chờ xác minh LinkedIn khi {label}."

    @staticmethod
    def _dismiss_overlays(page: Any) -> None:
        for sel in (
            'button[action-type="ACCEPT"]',
            'button:has-text("Accept")',
            'button:has-text("Chấp nhận")',
            'button[aria-label="Dismiss"]',
            'button[aria-label="Bỏ qua"]',
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=1200)
                    page.wait_for_timeout(200)
            except Exception:
                pass

    @staticmethod
    def _inspect_top_card_follow_state(page: Any) -> Dict[str, Any]:
        """Kiểm tra trạng thái Follow CHỈ trong top-card chính (loại trừ sidebar gợi ý)."""
        js = """() => {
            const isFollowTxt = (s) => /^(follow|\\+?\\s*follow|theo d[oõ]i|\\+?\\s*theo d[oõ]i)$/i.test((s || '').trim());
            const isFollowingTxt = (s) => /^(following|đang theo d[oõ]i|unfollow|b[ỏo] theo d[oõ]i)$/i.test((s || '').trim());
            const containers = [
                '.org-top-card-primary-actions',
                '.org-top-card',
                '.pv-top-card-v2-ctas',
                '.pvs-profile-actions',
                '.pv-top-card',
                'main > section:first-of-type',
                '.scaffold-layout__main section:first-of-type'
            ];
            let seenFollowing = false;
            let hasFollowBtn = false;
            let hasMoreBtn = false;

            for (const csel of containers) {
                const root = document.querySelector(csel);
                if (!root) continue;
                const btns = root.querySelectorAll('button');
                for (const b of btns) {
                    if (b.closest('aside, .scaffold-layout__aside, .artdeco-carousel, .org-similar-orgs')) continue;
                    const rect = b.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const txt = (b.innerText || '').trim().replace(/\\s+/g, ' ');
                    const aria = (b.getAttribute('aria-label') || '').trim();
                    const pressed = b.getAttribute('aria-pressed');

                    if (isFollowingTxt(txt) || (pressed === 'true' && /follow|theo d[oõ]i/i.test(txt + ' ' + aria))) {
                        seenFollowing = true;
                    } else if (isFollowTxt(txt) || (/^(follow|theo d[oõ]i)\\b/i.test(aria) && !/follower/i.test(aria))) {
                        hasFollowBtn = true;
                    } else if (/^(more|xem thêm|thêm)$/i.test(txt) || /more actions|tác vụ khác/i.test(aria)) {
                        hasMoreBtn = true;
                    }
                }
                if (seenFollowing || hasFollowBtn) break;
            }
            return { seenFollowing, hasFollowBtn, hasMoreBtn };
        }"""
        try:
            return page.evaluate(js) or {}
        except Exception:
            return {}

    @staticmethod
    def _click_top_card_follow(page: Any) -> bool:
        """Click đúng nút Follow trong top-card chính (hỗ trợ cả dropdown More trên /in/)."""
        js_click = """() => {
            const isFollowTxt = (s) => /^(follow|\\+?\\s*follow|theo d[oõ]i|\\+?\\s*theo d[oõ]i)$/i.test((s || '').trim());
            const containers = [
                '.org-top-card-primary-actions',
                '.org-top-card',
                '.pv-top-card-v2-ctas',
                '.pvs-profile-actions',
                '.pv-top-card',
                'main > section:first-of-type',
                '.scaffold-layout__main section:first-of-type'
            ];
            for (const csel of containers) {
                const root = document.querySelector(csel);
                if (!root) continue;
                for (const b of root.querySelectorAll('button')) {
                    if (b.closest('aside, .scaffold-layout__aside, .artdeco-carousel, .org-similar-orgs')) continue;
                    const rect = b.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const txt = (b.innerText || '').trim().replace(/\\s+/g, ' ');
                    const aria = (b.getAttribute('aria-label') || '').trim();
                    if (isFollowTxt(txt) || (/^(follow|theo d[oõ]i)\\b/i.test(aria) && !/follower/i.test(aria))) {
                        b.scrollIntoView({block: 'center'});
                        b.click();
                        return true;
                    }
                }
            }
            return false;
        }"""
        try:
            if page.evaluate(js_click):
                return True
        except Exception:
            pass

        js_open_more = """() => {
            const containers = ['.pv-top-card-v2-ctas', '.pvs-profile-actions', '.pv-top-card', 'main > section:first-of-type'];
            for (const csel of containers) {
                const root = document.querySelector(csel);
                if (!root) continue;
                for (const b of root.querySelectorAll('button')) {
                    if (b.closest('aside, .scaffold-layout__aside')) continue;
                    const txt = (b.innerText || '').trim().replace(/\\s+/g, ' ');
                    const aria = (b.getAttribute('aria-label') || '').trim();
                    if (/^(more|xem thêm|thêm)$/i.test(txt) || /more actions|tác vụ khác/i.test(aria)) {
                        b.click();
                        return true;
                    }
                }
            }
            return false;
        }"""
        try:
            if page.evaluate(js_open_more):
                page.wait_for_timeout(600)
                return bool(
                    page.evaluate(
                        """() => {
                            const items = document.querySelectorAll('.artdeco-dropdown__content [role="button"], .artdeco-dropdown__content button, .artdeco-dropdown__item');
                            for (const el of items) {
                                const t = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                                if (/^(follow|theo d[oõ]i)\\b/i.test(t) && !/unfollow|b[ỏo] theo d[oõ]i/i.test(t)) {
                                    el.click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )
                )
        except Exception:
            pass
        return False

    @staticmethod
    def _is_browser_closed_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(k in msg for k in ("target closed", "browser has been closed", "context closed", "page closed"))

    def _nav_attempt_plan(self, canonical_url: str, nav_try: int) -> Tuple[str, str, int]:
        """Trả về (url, wait_until, timeout_ms) cho mỗi lần thử điều hướng LinkedIn."""
        target_nav = canonical_url if nav_try < 3 else canonical_url.rstrip("/")
        wait_until = "domcontentloaded" if (nav_try % 2 == 1) else "commit"
        nav_timeout_ms = (self.timeout + min(nav_try - 1, 4) * 5) * 1000
        return target_nav, wait_until, nav_timeout_ms

    def _warmup_before_nav(self, page: Any, nav_try: int) -> None:
        """Dọn route/chạm robots.txt từ lần thử 3 để né NS_ERROR_NET_RESET."""
        if nav_try == 3:
            try:
                if self._context is not None:
                    self._context.unroute("**/*")
            except Exception:
                pass
        if nav_try >= 3:
            try:
                page.goto("about:blank", wait_until="commit", timeout=5000)
            except Exception:
                pass
            try:
                page.goto(f"{LI_BASE}/robots.txt", wait_until="commit", timeout=min(self.timeout, 12) * 1000)
                page.wait_for_timeout(800)
            except Exception:
                pass

    @staticmethod
    def _nav_retry_delay_ms(nav_try: int, err_line: str) -> int:
        """Backoff tăng dần; lỗi reset mạng chờ lâu hơn lỗi thường."""
        is_net_reset = (
            "NS_ERROR_NET_RESET" in err_line
            or "NS_ERROR_CONNECTION" in err_line
            or "Timeout" in err_line
        )
        backoff_s = (2.0 if is_net_reset else 1.2) * nav_try
        return int(min(backoff_s, 20.0) * 1000)

    @staticmethod
    def _nav_reset_error(err_txt: str, max_nav_tries: int) -> str:
        return (
            f"Camoufox bị reset kết nối tới LinkedIn ({err_txt}) sau {max_nav_tries} lần thử. "
            f"Hãy thử: (1) chờ mạng ổn hơn/VPN khác, (2) chạy với --li-show-browser để kiểm tra, "
            f"(3) tăng --li-nav-retries, hoặc (4) thêm Proxy ở [S]->[1]."
        )

    def _capture_proof_screenshot(self, page: Any, task_id: str, slug: str) -> str:
        try:
            shots_dir = BASE_DIR / "screenshots"
            shots_dir.mkdir(parents=True, exist_ok=True)
            safe_slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", slug or "target")[:40]
            ts = int(time.time())
            dest = shots_dir / f"li_{task_id or ts}_{safe_slug}.png"
            try:
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(500)
            except Exception:
                pass
            page.screenshot(path=str(dest), full_page=False)
            return str(dest) if dest.exists() else ""
        except Exception:
            return ""

    def _camoufox_follow_and_screenshot(
        self,
        kind: str,
        slug: str,
        canonical_url: str,
        task_id: str = "",
        take_screenshot: bool = True,
        retry_after_crash: bool = True,
    ) -> Dict[str, Any]:
        ok_b, err_b = self._ensure_browser()
        if not ok_b:
            return {"ok": False, "error": err_b}

        page = self._page
        api_capture: Dict[str, Any] = {}

        def _on_response(resp: Any) -> None:
            try:
                u = resp.url or ""
                if resp.request.method == "POST" and "/voyager/api/feed/dash/followingStates/" in u:
                    api_capture["status"] = resp.status
                    api_capture["url"] = u
            except Exception:
                pass

        page.on("response", _on_response)
        try:
            last_nav_err: Optional[Exception] = None
            nav_ok = False
            max_nav_tries = max(1, safe_int(getattr(self, "nav_retries", 10), 10))
            for nav_try in range(1, max_nav_tries + 1):
                try:
                    target_nav, wait_until, nav_timeout_ms = self._nav_attempt_plan(canonical_url, nav_try)
                    self._warmup_before_nav(page, nav_try)
                    page.goto(target_nav, wait_until=wait_until, timeout=nav_timeout_ms)
                    nav_ok = True
                    break
                except Exception as nav_exc:
                    last_nav_err = nav_exc
                    if self._is_browser_closed_error(nav_exc):
                        raise
                    err_line = str(nav_exc).splitlines()[0]
                    print(
                        f"  {C.YELLOW}[CAMOUFOX-LI]{C.RESET} Lỗi tải trang (lần {nav_try}/{max_nav_tries}): {err_line}"
                    )
                    if nav_try < max_nav_tries:
                        page.wait_for_timeout(self._nav_retry_delay_ms(nav_try, err_line))

            if not nav_ok and last_nav_err is not None:
                err_txt = str(last_nav_err).splitlines()[0]
                if "NS_ERROR_NET_RESET" in err_txt or "NS_ERROR_CONNECTION" in err_txt:
                    return {"ok": False, "error": self._nav_reset_error(err_txt, max_nav_tries)}
                raise last_nav_err

            page.wait_for_timeout(random.randint(2200, 3200))

            cur_url = (page.url or "").lower()
            if any(k in cur_url for k in ("/login", "/uas/login", "/authwall", "/signup")):
                return {
                    "ok": False,
                    "auth_expired": True,
                    "error": "Cookie LinkedIn đã hết hạn (bị chuyển hướng về trang đăng nhập / authwall).",
                }

            ok_cap, cap_err = self._wait_if_captcha(page, f"Follow {slug or canonical_url}")
            if not ok_cap:
                return {"ok": False, "captcha": True, "error": cap_err}

            self._dismiss_overlays(page)

            body_text = ""
            try:
                body_text = (page.inner_text("body", timeout=3500) or "")[:1400].lower()
            except Exception:
                pass
            if any(
                kw in body_text
                for kw in (
                    "this page doesn’t exist",
                    "this page doesn't exist",
                    "page not found",
                    "không tìm thấy trang",
                    "this linkedin page isn’t available",
                )
            ):
                return {"ok": False, "not_found": True, "error": f"Trang LinkedIn '{slug or canonical_url}' không tồn tại (404)."}

            state: Dict[str, Any] = {}
            deadline_load = time.time() + 9.0
            while time.time() < deadline_load:
                state = self._inspect_top_card_follow_state(page)
                if state.get("seenFollowing") or state.get("hasFollowBtn") or state.get("hasMoreBtn"):
                    break
                page.wait_for_timeout(350)

            if state.get("seenFollowing"):
                self._sync_refreshed_cookies_from_browser()
                shot_path = self._capture_proof_screenshot(page, task_id, slug) if take_screenshot else ""
                return {
                    "ok": True,
                    "action": "follow",
                    "target": slug or canonical_url,
                    "kind": kind,
                    "via": "camoufox (already_following)",
                    "screenshot_path": shot_path,
                }

            clicked = self._click_top_card_follow(page)
            if not clicked:
                if self._detect_captcha_or_checkpoint(page):
                    return {"ok": False, "captcha": True, "error": f"LinkedIn bật xác minh khi mở {slug}."}
                return {
                    "ok": False,
                    "error": f"Không tìm thấy nút Follow trong top-card LinkedIn cho '{slug or canonical_url}'.",
                }

            confirmed = False
            deadline_confirm = time.time() + 7.5
            while time.time() < deadline_confirm:
                if api_capture.get("status") in (200, 201, 204):
                    confirmed = True
                    break
                cur_st = self._inspect_top_card_follow_state(page)
                if cur_st.get("seenFollowing"):
                    confirmed = True
                    break
                page.wait_for_timeout(350)

            self._sync_refreshed_cookies_from_browser()

            if api_capture.get("status") in (401, 403):
                return {"ok": False, "auth_expired": True, "error": "Cookie LinkedIn hết hạn khi gửi lệnh Follow."}
            if api_capture.get("status") == 429:
                return {"ok": False, "rate_limited": True, "error": "LinkedIn giới hạn tốc độ Follow (HTTP 429)."}

            if confirmed:
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                except Exception:
                    pass
                shot_path = self._capture_proof_screenshot(page, task_id, slug) if take_screenshot else ""
                return {
                    "ok": True,
                    "action": "follow",
                    "target": slug or canonical_url,
                    "kind": kind,
                    "via": "camoufox",
                    "screenshot_path": shot_path,
                }

            if self._detect_captcha_or_checkpoint(page):
                return {"ok": False, "captcha": True, "error": f"LinkedIn bật Captcha sau khi bấm Follow {slug}."}

            return {
                "ok": False,
                "error": f"Đã bấm Follow '{slug}' nhưng LinkedIn chưa xác nhận trạng thái Following.",
            }
        except Exception as exc:
            if retry_after_crash and self._is_browser_closed_error(exc):
                print(f"  {C.YELLOW}[CAMOUFOX-LI]{C.RESET} Trình duyệt bị đóng bất ngờ -> Tự khởi động lại 1 lần...")
                self.close()
                return self._camoufox_follow_and_screenshot(
                    kind, slug, canonical_url, task_id=task_id,
                    take_screenshot=take_screenshot, retry_after_crash=False,
                )
            return {"ok": False, "error": f"Lỗi Camoufox LinkedIn ({slug}): {exc}"}
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

    def execute_task(
        self,
        action: str,
        target_url: str,
        fallback_target: str = "",
        task_id: str = "",
        take_screenshot: bool = True,
    ) -> Dict[str, Any]:
        """Thực hiện nhiệm vụ LinkedIn Follow (Camoufox + chụp ảnh, hoặc Voyager HTTP fallback)."""
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Chưa cấu hình LinkedIn Cookie (nhấn [L] để nhập)."}

        act = (action or "follow").strip().lower()
        if act not in ("follow", ""):
            return {"ok": False, "error": f"Chưa hỗ trợ tự động hành động LinkedIn '{act}'."}

        kind, slug, canonical_url = extract_linkedin_target(target_url, fallback_target)
        if not canonical_url:
            return {"ok": False, "error": f"Không trích xuất được URL LinkedIn từ '{target_url or fallback_target}'."}

        if USING_CAMOUFOX:
            return self._camoufox_follow_and_screenshot(
                kind, slug, canonical_url, task_id=task_id, take_screenshot=take_screenshot
            )

        if kind in ("company", "school") and slug:
            return self._http_follow_company(slug)

        return {
            "ok": False,
            "error": "Trang cá nhân LinkedIn (/in/) hoặc chụp ảnh minh chứng cần cài đặt Camoufox.",
        }


# ============================================================================
# PR.SOCIAL WEB CABINET CLIENT (RETRY 429/5XX + PROXY + PRESERVE LOCKED)
# ============================================================================

class PRSocialWebClient(BaseWebClient):
    def __init__(self, cookie: str = "", har_path: str = "", lang: str = "vi", timeout: int = 15, proxy: str = ""):
        super().__init__(cookie=cookie, timeout=timeout, proxy=proxy)
        self.har_path = (har_path or "").strip()
        self.lang = lang or "vi"
        self.errors: List[str] = []
        self.har_pages: Dict[str, Dict[str, Any]] = {}
        self.har_apis: Dict[str, Dict[str, Any]] = {}
        self.har_apis_full: Dict[str, Dict[str, Any]] = {}

        if self.har_path:
            self._load_har(self.har_path)

    def _load_har(self, path: str) -> None:
        p = Path(path)
        if not p.exists():
            self.errors.append(f"Không tìm thấy file HAR: {path}")
            return
        try:
            har = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception as exc:
            self.errors.append(f"Lỗi đọc HAR: {exc}")
            return

        for entry in har.get("log", {}).get("entries", []):
            url = entry.get("request", {}).get("url", "")
            res = entry.get("response", {})
            if res.get("status") != 200:
                continue
            content = res.get("content", {})
            text = content.get("text", "")
            mime = content.get("mimeType", "")
            if not text:
                continue
            parsed = urllib.parse.urlparse(url)
            if (parsed.hostname or "").lower() not in ("pr.social", "www.pr.social"):
                continue
            if "application/json" in mime:
                try:
                    parsed_json = json.loads(text)
                    self.har_apis[parsed.path] = parsed_json
                    full_key = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
                    self.har_apis_full[full_key] = parsed_json
                except json.JSONDecodeError:
                    pass
            elif "text/html" in mime:
                cab = extract_cab_data(text)
                if cab:
                    self.har_pages[parsed.path] = cab

    def _web_headers(self, referer: str = "/dashboard", is_api: bool = False) -> Dict[str, str]:
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept-Language": f"{self.lang},en-US;q=0.9,en;q=0.8",
            "Referer": f"{WEB_BASE}{referer}",
            "Sec-Fetch-Site": "same-origin",
        }
        if not USING_CURL_CFFI:
            h["Accept-Encoding"] = "gzip, deflate"
        if is_api:
            h.update({"Accept": "*/*", "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors"})
        else:
            h.update({
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
            })
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def verify_auth(self) -> Dict[str, Any]:
        if self.har_path and not self.cookie:
            return {"ok": True, "detail": f"Chế độ HAR Offline ({Path(self.har_path).name})"}
        if not self.cookie:
            return {"ok": False, "detail": "Chưa cấu hình PR.SOCIAL Web Cookie"}
        res = self.web_api("GET", "/api/cabinet/frame", referer="/dashboard", retries=1)
        user = (res or {}).get("user") if isinstance(res, dict) else None
        if user:
            return {
                "ok": True,
                "detail": f"Hợp lệ (@{safe_str(user.get('username'))}, Số dư: {fmt_money(user.get('balance'))})",
            }
        if self.last_status_code in (401, 403):
            return {"ok": False, "auth_expired": True, "detail": f"Cookie hết hạn (HTTP {self.last_status_code})"}
        return {"ok": False, "detail": self.last_error or "Không xác thực được phiên PR.SOCIAL"}

    def web_api(
        self,
        method: str,
        path: str,
        referer: str = "/dashboard",
        json_body: Optional[Dict[str, Any]] = None,
        retries: int = 3,
    ) -> Optional[Dict[str, Any]]:
        if self.har_path and method.upper() == "GET":
            if path in self.har_apis_full:
                return self.har_apis_full[path]
            base_path = path.split("?", 1)[0]
            return self.har_apis.get(base_path)
        if not self.cookie:
            self.last_status_code = 0
            self.last_error = "Thiếu Web Cookie"
            return None

        attempts = max(1, retries) if method.upper() == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                resp = self.session.request(
                    method=method,
                    url=f"{WEB_BASE}{path}",
                    headers=self._web_headers(referer=referer, is_api=True),
                    json=json_body,
                    timeout=self.timeout,
                )
                self.last_status_code = resp.status_code
                if resp.status_code == 200:
                    self.last_error = ""
                    return resp.json()
                if attempt < attempts and (resp.status_code == 429 or resp.status_code >= 500):
                    wait_s = self._retry_after_seconds(resp, default_wait=0.8 * attempt, cap=10.0)
                    time.sleep(wait_s)
                    continue
                self.last_error = f"{method} {path}: HTTP {resp.status_code}"
                return None
            except Exception as exc:
                self.last_error = f"{method} {path}: {exc}"
                if attempt < attempts:
                    time.sleep(0.7 * attempt)
                    continue
                return None
        return None

    def web_page_cab(self, page_path: str, retries: int = 2, req_timeout: int = 12) -> Optional[Dict[str, Any]]:
        if self.har_path:
            return self.har_pages.get(page_path)
        if not self.cookie:
            return None

        last_err = ""
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = self.session.get(
                    f"{WEB_BASE}{page_path}",
                    headers=self._web_headers(referer="/dashboard", is_api=False),
                    timeout=req_timeout,
                    allow_redirects=True,
                )
                self.last_status_code = resp.status_code
                if resp.status_code == 429 and attempt < retries:
                    time.sleep(self._retry_after_seconds(resp, default_wait=1.2 * attempt, cap=10.0))
                    continue
                if resp.status_code != 200:
                    last_err = f"GET {page_path}: HTTP {resp.status_code}"
                    if attempt < retries and resp.status_code >= 500:
                        time.sleep(0.8 * attempt)
                        continue
                    break
                if "/login" in (getattr(resp, "url", "") or ""):
                    self.errors.append("Web Cookie đã hết hạn hoặc không hợp lệ (bị chuyển hướng về /login).")
                    return None
                cab = extract_cab_data(resp.text)
                if cab:
                    return cab
                last_err = f"GET {page_path}: Không tìm thấy dữ liệu cab-data trong trang."
                break
            except Exception as exc:
                last_err = f"GET {page_path}: Lỗi kết nối ({exc})"
                if attempt < retries:
                    time.sleep(0.8 * attempt)

        if last_err:
            self.last_error = last_err
            self.errors.append(last_err)
        return None

    def web_withdraw(self, amount: float, method: str, address: str) -> Dict[str, Any]:
        if not self.cookie:
            return {"ok": False, "error": "cookie_required", "message": "Rút tiền cần nhập Web Cookie ở mục [K]."}
        res = self.web_api(
            "POST",
            "/api/wallet/withdraw",
            referer="/wallet",
            json_body={
                "amount": amount,
                "method": method,
                "wallet_address": address,
                "key": "",
            },
        )
        return res or {"ok": False, "error": "withdraw_failed", "message": self.last_error or "Không gửi được lệnh rút tiền."}

    def _upload_multipart_screenshot(self, path: str, file_path: Path, referer: str = "/my-tasks") -> Dict[str, Any]:
        if not self.cookie:
            return {"ok": False, "error": "cookie_required", "message": "Cần nhập Web Cookie trước."}
        if not file_path.exists() or not file_path.is_file():
            return {"ok": False, "error": "file_not_found", "message": f"Không tìm thấy file ảnh: {file_path}"}

        ext = file_path.suffix.lower()
        mime_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }
        mime_type = mime_map.get(ext, "image/png")

        headers = self._web_headers(referer=referer, is_api=True)
        headers.pop("Content-Type", None)

        try:
            if USING_CURL_CFFI and hasattr(http_lib, "CurlMime"):
                mp = http_lib.CurlMime()
                try:
                    mp.addpart(
                        name="screenshot",
                        content_type=mime_type,
                        filename=file_path.name,
                        local_path=str(file_path),
                    )
                    resp = self.session.post(
                        f"{WEB_BASE}{path}",
                        headers=headers,
                        multipart=mp,
                        timeout=max(self.timeout, 45),
                    )
                finally:
                    mp.close()
            else:
                with open(file_path, "rb") as f:
                    resp = self.session.post(
                        f"{WEB_BASE}{path}",
                        headers=headers,
                        files={"screenshot": (file_path.name, f, mime_type)},
                        timeout=max(self.timeout, 45),
                    )
            try:
                data = resp.json()
            except Exception:
                data = {"ok": resp.status_code == 200, "status_code": resp.status_code, "raw": resp.text[:300]}
            if isinstance(data, dict):
                data.setdefault("status_code", resp.status_code)
            return data
        except Exception as exc:
            return {"ok": False, "error": "upload_failed", "message": str(exc)}

    def fetch_tasks_meta(self, page: int = 1, platform: str = "", sort: str = "reward") -> Dict[str, Any]:
        params = {"lang": self.lang, "sort": sort or "reward", "p": str(max(1, page))}
        if platform:
            params["net"] = canonical_platform(platform)
        query = urllib.parse.urlencode(params)
        res = self.web_api("GET", f"/api/cabinet/tasks?{query}", referer="/tasks")
        if res and res.get("ok"):
            return res
        cab = (self.web_page_cab("/tasks") or {}).get("page") or {}
        return cab

    def fetch_tasks_list(
        self,
        page: int = 1,
        platform: str = "",
        action: str = "",
        sort: str = "reward",
        next_flag: bool = False,
    ) -> Dict[str, Any]:
        params = {"sort": sort or "reward", "p": str(max(1, page))}
        if platform:
            params["net"] = canonical_platform(platform)
        if action:
            params["action"] = action
        if next_flag:
            params["next"] = "1"
        query = urllib.parse.urlencode(params)
        res = self.web_api("GET", f"/api/cabinet/tasks/list?{query}", referer="/tasks")
        return res or {"ok": False, "error": self.last_error or "fetch_tasks_failed"}

    def task_start(self, task_id: Any, social_account_id: int) -> Dict[str, Any]:
        if not self.cookie:
            return {"ok": False, "error": "cookie_required", "message": "Cần nhập Web Cookie ở mục [K]."}
        try:
            resp = self.session.post(
                f"{WEB_BASE}/api/tasks/{task_id}/start",
                headers=self._web_headers(referer="/tasks", is_api=True),
                json={"social_account_id": int(social_account_id)},
                timeout=max(self.timeout, 20),
            )
            self.last_status_code = resp.status_code
            try:
                data = resp.json()
            except Exception:
                data = {"ok": False, "error": f"HTTP {resp.status_code}", "raw": resp.text[:250]}

            if isinstance(data, dict):
                data["status_code"] = resp.status_code
                err_txt = safe_str(data.get("error"), "").lower()
                if resp.status_code == 400 and data.get("completion") and (
                    data.get("code") == "ALREADY_CLAIMED" or "already claimed" in err_txt
                ):
                    data["ok"] = True
                    data["already_claimed"] = True
                elif resp.status_code == 200:
                    data.setdefault("ok", True)
                else:
                    data.setdefault("ok", False)
            return data
        except Exception as exc:
            return {"ok": False, "error": "start_failed", "message": str(exc)}

    def task_api_check(self, task_id: Any) -> Dict[str, Any]:
        if not self.cookie:
            return {"ok": False, "error": "cookie_required"}
        try:
            resp = self.session.post(
                f"{WEB_BASE}/api/tasks/{task_id}/api-check",
                headers=self._web_headers(referer="/tasks", is_api=True),
                json={},
                timeout=max(self.timeout, 20),
            )
            self.last_status_code = resp.status_code
            try:
                data = resp.json()
            except Exception:
                data = {"ok": False, "error": f"HTTP {resp.status_code}", "raw": resp.text[:250]}
            if isinstance(data, dict):
                data["status_code"] = resp.status_code
            return data
        except Exception as exc:
            return {"ok": False, "error": "api_check_failed", "message": str(exc)}

    def task_submit_screenshot(self, task_id: Any, screenshot_path: str) -> Dict[str, Any]:
        p = Path(screenshot_path.strip().strip('"').strip("'"))
        return self._upload_multipart_screenshot(f"/api/tasks/{task_id}/submit", p, referer="/my-tasks")

    def task_cancel(self, task_id: Any) -> Dict[str, Any]:
        if not self.cookie:
            return {"ok": False, "error": "cookie_required"}
        try:
            resp = self.session.post(
                f"{WEB_BASE}/api/tasks/{task_id}/cancel",
                headers=self._web_headers(referer="/my-tasks", is_api=True),
                json={},
                timeout=max(self.timeout, 20),
            )
            self.last_status_code = resp.status_code
            try:
                data = resp.json()
            except Exception:
                data = {"ok": resp.status_code == 200, "status_code": resp.status_code}
            if isinstance(data, dict):
                data["status_code"] = resp.status_code
            return data
        except Exception as exc:
            return {"ok": False, "error": "cancel_failed", "message": str(exc)}

    def get_my_task_detail(self, completion_id: Any) -> Dict[str, Any]:
        q = urllib.parse.urlencode({"lang": self.lang, "src": "manual", "open": str(completion_id)})
        return self.web_api("GET", f"/api/cabinet/my-tasks?{q}", referer="/my-tasks") or {}

    def collect_all(self, platform_filter: str = "", sort: str = "reward") -> Dict[str, Any]:
        self.errors = []
        has_web = bool(self.cookie or self.har_path)

        cab_frame: Dict[str, Any] = {}
        cab_dash: Dict[str, Any] = {}
        cab_prof: Dict[str, Any] = {}
        cab_wal: Dict[str, Any] = {}
        cab_ref: Dict[str, Any] = {}
        cab_tasks: Dict[str, Any] = {}
        cab_mytasks: Dict[str, Any] = {}
        cab_lb: Dict[str, Any] = {}

        if not has_web:
            self.errors.append("Chưa nhập Web Cookie. Hãy nhấn [K] để dán Cookie từ trình duyệt.")
        else:
            cab_frame = self.web_api("GET", "/api/cabinet/frame") or {}
            dash_doc = self.web_page_cab("/dashboard", retries=2, req_timeout=12) or {}
            if not cab_frame:
                cab_frame = dash_doc.get("frame") or {}
            cab_dash = dash_doc.get("page") or {}

            if cab_frame.get("user"):
                self.errors = [e for e in self.errors if not e.startswith("GET /dashboard: Lỗi kết nối")]

            if not any("/login" in e for e in self.errors):
                cab_prof = (
                    self.web_api("GET", "/api/cabinet/profile", referer="/profile")
                    or (self.web_page_cab("/profile", retries=2, req_timeout=12) or {}).get("page")
                    or {}
                )
                cab_wal = (
                    self.web_api("GET", "/api/cabinet/wallet", referer="/wallet")
                    or (self.web_page_cab("/wallet", retries=2, req_timeout=12) or {}).get("page")
                    or {}
                )
                cab_ref = (self.web_page_cab("/referrals", retries=2, req_timeout=12) or {}).get("page") or {}
                tasks_q = {"lang": self.lang, "sort": sort or "reward", "p": "1"}
                if platform_filter:
                    tasks_q["net"] = canonical_platform(platform_filter)
                cab_tasks = (
                    self.web_api("GET", f"/api/cabinet/tasks?{urllib.parse.urlencode(tasks_q)}", referer="/tasks")
                    or (self.web_page_cab("/tasks", retries=2, req_timeout=12) or {}).get("page")
                    or {}
                )
                cab_mytasks = (self.web_page_cab("/my-tasks", retries=2, req_timeout=12) or {}).get("page") or {}
                cab_lb = (self.web_page_cab("/leaderboard", retries=2, req_timeout=12) or {}).get("page") or {}

        dedup_errors: List[str] = []
        for err in self.errors:
            if err not in dedup_errors:
                dedup_errors.append(err)
        self.errors = dedup_errors

        f_user = cab_frame.get("user") or {}
        p_person = cab_prof.get("person") or {}
        p_stats = cab_prof.get("stats") or {}
        p_tg = cab_prof.get("telegram") or {}

        balance = safe_float(cab_wal.get("balance", f_user.get("balance", cab_dash.get("balance"))))
        ref_code = safe_str(f_user.get("ref_code") or cab_ref.get("ref_code"), "")

        account = {
            "id": f_user.get("id"),
            "username": f_user.get("username") or p_person.get("name"),
            "email": p_person.get("email") or f_user.get("email"),
            "email_verified": p_person.get("email_verified"),
            "status": f_user.get("status") or p_person.get("status") or "-",
            "trusted": f_user.get("trusted"),
            "balance": balance,
            "streak_days": safe_int(p_stats.get("streak") or cab_dash.get("streak")),
            "created_at": f_user.get("created_at") or p_person.get("joined_at"),
            "telegram": p_tg if p_tg else {},
            "ref_code": ref_code or "-",
            "ref_link": f"https://pr.social/?ref={ref_code}" if ref_code else "-",
        }

        d_today = cab_dash.get("today") or {}
        mt_periods = cab_mytasks.get("periods") or {}
        d_paid = cab_dash.get("paid") or (cab_wal.get("payouts") or {}).get("paid") or {}

        earnings = {
            "balance": balance,
            "today_earned": safe_float(d_today.get("earned")),
            "today_tasks": safe_int(d_today.get("tasks")),
            "month_earned": safe_float((mt_periods.get("month") or {}).get("sum")),
            "month_tasks": safe_int((mt_periods.get("month") or {}).get("tasks")),
            "total_earned": safe_float((mt_periods.get("all") or {}).get("sum", p_stats.get("earned"))),
            "total_tasks": safe_int((mt_periods.get("all") or {}).get("tasks", p_stats.get("approved"))),
            "paid_sum": safe_float(d_paid.get("sum")),
            "paid_count": safe_int(d_paid.get("times", d_paid.get("n"))),
            "by_network": cab_mytasks.get("networks") or [],
        }

        raw_socials = cab_prof.get("accounts") or cab_tasks.get("accounts") or []
        levels = cab_tasks.get("levels") or {}
        socials: List[Dict[str, Any]] = []
        for s in raw_socials:
            if not isinstance(s, dict):
                continue
            plat = canonical_platform(safe_str(s.get("platform") or s.get("network"), ""))
            lvl = levels.get(plat) or {}
            socials.append({
                "id": s.get("id"),
                "platform": plat,
                "username": safe_str(s.get("username") or s.get("handle"), ""),
                "state": safe_str(s.get("state") or s.get("status"), "ok"),
                "tasks_done": s.get("tasks") if s.get("tasks") is not None else s.get("tasks_done"),
                "grade": s.get("grade") or lvl.get("grade"),
                "score": s.get("score") if s.get("score") is not None else lvl.get("score"),
                "linked_at": safe_str(s.get("linked") or s.get("linked_at") or s.get("checked_at"), "-"),
            })

        site_kinds = cab_tasks.get("site_kinds") or cab_mytasks.get("site_kinds") or {}
        raw_tasks = ((cab_tasks.get("list") or {}).get("rows")) or []
        canon_filter = canonical_platform(platform_filter) if platform_filter else ""
        tasks_list: List[Dict[str, Any]] = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            plat = canonical_platform(safe_str(t.get("platform") or t.get("network"), ""))
            act = safe_str(t.get("action") or t.get("type"), "")
            if canon_filter and plat != canon_filter:
                continue
            kind_key = f"{plat}:{act.lower()}"
            tasks_list.append({
                "id": safe_str(t.get("id") or t.get("order_id"), ""),
                "platform": plat,
                "action": act,
                "label": safe_str(t.get("label") or t.get("title") or act, ""),
                "target": safe_str(t.get("target") or t.get("url") or t.get("username"), ""),
                "reward": safe_float(t.get("reward") or t.get("rate") or t.get("price")),
                "left": safe_int(t.get("left") or t.get("remaining") or t.get("available")),
                "level": t.get("level"),
                "locked": bool(t.get("locked")),
                "api_check": bool(site_kinds.get(kind_key)),
            })

        active_task = cab_tasks.get("active") or cab_mytasks.get("active")
        if not active_task:
            for r in ((cab_mytasks.get("list") or {}).get("rows")) or []:
                if isinstance(r, dict) and r.get("status") == "in_progress":
                    active_task = r
                    break

        task_meta = {
            "site_kinds": site_kinds,
            "cooldown_sec": safe_int(cab_tasks.get("cooldown_sec"), 5),
            "attempts_max": safe_int(cab_tasks.get("attempts_max"), 5),
            "active": active_task,
            "list_page": safe_int((cab_tasks.get("list") or {}).get("page"), 1),
            "list_pages": safe_int((cab_tasks.get("list") or {}).get("pages"), 1),
            "list_total": safe_int((cab_tasks.get("list") or {}).get("total"), len(tasks_list)),
        }

        raw_hist = cab_dash.get("recent") or ((cab_mytasks.get("list") or {}).get("rows")) or []
        history_list: List[Dict[str, Any]] = []
        for h in raw_hist:
            if not isinstance(h, dict):
                continue
            history_list.append({
                "platform": canonical_platform(safe_str(h.get("platform") or h.get("network"), "")),
                "label": safe_str(h.get("label") or h.get("action"), ""),
                "target": safe_str(h.get("target") or h.get("url"), ""),
                "reward": safe_float(h.get("reward") or h.get("sum")),
                "status": safe_str(h.get("status") or h.get("state"), "approved"),
                "at": safe_str(h.get("at") or h.get("created_at") or h.get("done_at"), "-"),
            })

        lb_rows = ((cab_lb.get("boards") or {}).get("work") or {}).get("rows") or []
        lb_me = (cab_dash.get("board") or {}).get("me") or {}

        wd = cab_wal.get("withdraw") or {}
        wallet_info = {
            "balance": balance,
            "methods": wd.get("methods") or [],
            "addresses": wd.get("addresses") or {},
            "payouts": (cab_wal.get("payouts") or {}).get("hot") or [],
            "fee_pct": safe_float(wd.get("fee_pct")),
            "hold_minutes": safe_int(wd.get("hold_minutes")),
        }

        referrals_info = {
            "ref_code": ref_code or "-",
            "ref_link": f"https://pr.social/?ref={ref_code}" if ref_code else "-",
            "share_pct": safe_int(cab_ref.get("share_pct"), 10),
            "count": safe_int(cab_ref.get("count")),
            "working": safe_int(cab_ref.get("working")),
            "earned": safe_float(cab_ref.get("earned")),
        }

        modes = []
        if self.cookie:
            modes.append("Web Cookie")
        if self.har_path:
            modes.append(f"HAR ({Path(self.har_path).name})")

        return {
            "mode_label": " + ".join(modes) if modes else "Chưa cấu hình Web Cookie",
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "account": account,
            "earnings": earnings,
            "socials": socials,
            "tasks": tasks_list,
            "task_meta": task_meta,
            "history": history_list,
            "leaderboard": {"me": lb_me, "rows": lb_rows[:12]},
            "wallet": wallet_info,
            "referrals": referrals_info,
            "errors": list(self.errors),
        }
# ============================================================================
# BỘ VẼ DASHBOARD TRỰC TIẾP TRÊN CMD (6 TAB + BADGES v15.0)
# ============================================================================

def draw_box(title: str, lines: List[str], width: int, border_color: str = C.CYAN) -> None:
    inner = width - 4
    top_title = f" {title} " if title else ""
    dashes = max(0, width - 2 - visible_len(top_title))
    print(f"{border_color}┌{C.BOLD}{top_title}{C.RESET}{border_color}{'─' * dashes}┐{C.RESET}")
    for line in lines:
        padded = pad_right(line, inner)
        print(f"{border_color}│{C.RESET} {padded} {border_color}│{C.RESET}")
    print(f"{border_color}└{'─' * (width - 2)}┘{C.RESET}")


def draw_two_boxes(
    left_title: str,
    left_lines: List[str],
    right_title: str,
    right_lines: List[str],
    total_width: int,
    left_color: str = C.CYAN,
    right_color: str = C.GREEN,
) -> None:
    gap = 2
    w_left = (total_width - gap) // 2
    w_right = total_width - gap - w_left
    in_left = w_left - 4
    in_right = w_right - 4

    max_rows = max(len(left_lines), len(right_lines))
    l_pad = left_lines + [""] * (max_rows - len(left_lines))
    r_pad = right_lines + [""] * (max_rows - len(right_lines))

    lt = f" {left_title} "
    rt = f" {right_title} "
    ld = max(0, w_left - 2 - visible_len(lt))
    rd = max(0, w_right - 2 - visible_len(rt))

    print(
        f"{left_color}┌{C.BOLD}{lt}{C.RESET}{left_color}{'─' * ld}┐{C.RESET}"
        f"{' ' * gap}"
        f"{right_color}┌{C.BOLD}{rt}{C.RESET}{right_color}{'─' * rd}┐{C.RESET}"
    )
    for l_row, r_row in zip(l_pad, r_pad):
        print(
            f"{left_color}│{C.RESET} {pad_right(l_row, in_left)} {left_color}│{C.RESET}"
            f"{' ' * gap}"
            f"{right_color}│{C.RESET} {pad_right(r_row, in_right)} {right_color}│{C.RESET}"
        )
    print(
        f"{left_color}└{'─' * (w_left - 2)}┘{C.RESET}"
        f"{' ' * gap}"
        f"{right_color}└{'─' * (w_right - 2)}┘{C.RESET}"
    )


def render_cmd_dashboard(
    data: Dict[str, Any],
    active_tab: str,
    platform_filter: str = "",
    status_banner: str = "",
    do_clear: bool = True,
    ig_client: Optional[InstagramWebClient] = None,
    x_client: Optional[XWebClient] = None,
    gh_client: Optional[GitHubWebClient] = None,
    tt_client: Optional[TikTokWebClient] = None,
    li_client: Optional[LinkedInWebClient] = None,
    cfg: Optional[Dict[str, str]] = None,
    logger: Optional[SessionLogger] = None,
) -> None:
    if do_clear:
        clear_screen()
    W = get_term_width()
    acc = data.get("account") or {}
    earn = data.get("earnings") or {}
    socials = data.get("socials") or []
    tasks = data.get("tasks") or []
    task_meta = data.get("task_meta") or {}
    history = data.get("history") or []
    lb = data.get("leaderboard") or {}
    wallet = data.get("wallet") or {}
    refs = data.get("referrals") or {}
    errors = data.get("errors") or []

    uname = safe_str(acc.get("username"))
    uid = safe_str(acc.get("id"))
    mode_lbl = safe_str(data.get("mode_label"))
    fetched = safe_str(data.get("fetched_at"))

    ig_badge = f"{C.GREEN}IG: Bật{C.RESET}" if (ig_client and ig_client.is_configured) else f"{C.DIM}IG: Tắt [I]{C.RESET}"
    x_badge = f"{C.GREEN}X: Bật{C.RESET}" if (x_client and x_client.is_configured) else f"{C.DIM}X: Tắt [X]{C.RESET}"
    gh_badge = f"{C.GREEN}GH: Bật{C.RESET}" if (gh_client and gh_client.is_configured) else f"{C.DIM}GH: Tắt [G]{C.RESET}"
    if tt_client and tt_client.is_configured:
        if USING_CAMOUFOX:
            hl_tag = "Ngầm" if tt_client.headless else "Mở"
            tt_badge = f"{C.GREEN}TT: Camoufox({hl_tag}){C.RESET}"
        else:
            tt_badge = f"{C.YELLOW}TT: Thiếu Camoufox{C.RESET}"
    else:
        tt_badge = f"{C.DIM}TT: Tắt [T]{C.RESET}"

    if li_client and li_client.is_configured:
        if USING_CAMOUFOX:
            hl_li = "Ngầm" if li_client.headless else "Mở"
            li_badge = f"{C.GREEN}LI: Camoufox({hl_li}){C.RESET}"
        else:
            li_badge = f"{C.YELLOW}LI: HTTP{C.RESET}"
    else:
        li_badge = f"{C.DIM}LI: Tắt [L]{C.RESET}"

    proxy_val = (cfg or {}).get("proxy", "")
    min_rw = safe_float((cfg or {}).get("min_reward"), 0.0)
    extra_chips = []
    if proxy_val:
        extra_chips.append(f"{C.CYAN}Proxy: {mask_proxy_url(proxy_val)}{C.RESET}")
    if min_rw > 0:
        extra_chips.append(f"{C.YELLOW}MinRW: >= {fmt_money(min_rw)}{C.RESET}")
    extra_suffix = ("  |  " + "  |  ".join(extra_chips)) if extra_chips else ""

    header_line_1 = (
        f"{C.BOLD}{C.WHITE}PR{C.YELLOW}.{C.WHITE}SOCIAL — WEB CABINET CMD DASHBOARD v{VERSION}{C.RESET}  "
        f"{C.DIM}|{C.RESET}  User: {C.BOLD}{C.CYAN}{uname}{C.RESET} (#{uid})  "
        f"{C.DIM}|{C.RESET}  {fetched}"
    )
    header_line_2 = (
        f"Chế độ: {C.YELLOW}{mode_lbl}{C.RESET}  "
        f"{C.DIM}|{C.RESET}  Số dư: {C.BOLD}{C.GREEN}{fmt_money(earn.get('balance'))}{C.RESET}  "
        f"{C.DIM}|{C.RESET}  Task: {C.BOLD}{safe_int(task_meta.get('list_total'), len(tasks))}{C.RESET}"
        f"{extra_suffix}"
    )
    header_line_3 = (
        f"Auto Engine:  {ig_badge}  {C.DIM}|{C.RESET}  {x_badge}  {C.DIM}|{C.RESET}  "
        f"{gh_badge}  {C.DIM}|{C.RESET}  {tt_badge}  {C.DIM}|{C.RESET}  {li_badge}  {C.DIM}|{C.RESET}  "
        f"HTTP: {C.CYAN}{'curl_cffi' if USING_CURL_CFFI else 'requests'}{C.RESET}"
    )
    draw_box(f"BẢNG ĐIỀU KHIỂN WEB CABINET (v{VERSION})", [header_line_1, header_line_2, header_line_3], W, C.YELLOW)

    log_count = 0
    if logger is not None:
        log_count = logger.summarize(max_scan=500).get("total", 0)

    tabs = [
        ("1", "Tổng quan"),
        ("2", f"MXH ({len(socials)})"),
        ("3", f"Nhiệm vụ ({len(tasks)})"),
        ("4", "Lịch sử & BXH"),
        ("5", "Ví & Ref"),
        ("6", f"Nhật ký ({log_count})"),
    ]
    tab_parts = []
    for key, label in tabs:
        if key == active_tab:
            tab_parts.append(f"{C.BG_ACCENT}{C.BOLD}{C.WHITE} [{key}] {label} {C.RESET}")
        else:
            tab_parts.append(f"{C.DIM}[{key}] {label}{C.RESET}")
    print("  " + "  ".join(tab_parts))
    print()

    if status_banner:
        print(f"  {C.CYAN}>> {status_banner}{C.RESET}\n")

    if errors:
        err_lines = [f"{C.RED}• {e}{C.RESET}" for e in errors]
        draw_box("CẢNH BÁO PHIÊN WEB CABINET", err_lines, W, C.RED)
        print()

    if active_tab == "1":
        tg = acc.get("telegram") or {}
        tg_str = f"@{tg.get('username')}" if tg.get("linked") and tg.get("username") else "Chưa liên kết"
        trusted_str = f"{C.GREEN}Trusted{C.RESET}" if acc.get("trusted") else "Standard"
        email_ok = f"{C.GREEN}Đã xác minh{C.RESET}" if acc.get("email_verified") else "Chưa xác minh"

        acc_lines = [
            f"Username / ID : {C.BOLD}{uname}{C.RESET} (#{uid})",
            f"Email         : {safe_str(acc.get('email'))} ({email_ok})",
            f"Trạng thái    : {C.GREEN}{safe_str(acc.get('status'))}{C.RESET} ({trusted_str})",
            f"Telegram      : {tg_str}",
            f"Chuỗi ngày    : {C.YELLOW}{safe_int(acc.get('streak_days'))} ngày liên tiếp{C.RESET}",
            f"Ngày tham gia : {safe_str(acc.get('created_at'))[:19]}",
            f"Mã giới thiệu : {C.CYAN}{safe_str(acc.get('ref_code'))}{C.RESET}",
        ]

        me_lb = lb.get("me") or {}
        rank_str = f"#{safe_int(me_lb.get('place'))}" if me_lb.get("place") else "-"
        earn_lines = [
            f"Số dư khả dụng: {C.BOLD}{C.GREEN}{fmt_money(earn.get('balance'))}{C.RESET}",
            f"Kiếm hôm nay  : {C.GREEN}{fmt_money(earn.get('today_earned'))}{C.RESET} ({safe_int(earn.get('today_tasks'))} nhiệm vụ)",
            f"Kiếm tháng này: {C.GREEN}{fmt_money(earn.get('month_earned'))}{C.RESET} ({safe_int(earn.get('month_tasks'))} nhiệm vụ)",
            f"Tổng đã kiếm  : {C.BOLD}{C.GREEN}{fmt_money(earn.get('total_earned'))}{C.RESET} ({safe_int(earn.get('total_tasks'))} nhiệm vụ)",
            f"Tổng đã rút   : {fmt_money(earn.get('paid_sum'))} ({safe_int(earn.get('paid_count'))} lần)",
            f"Hạng tuần này : {C.YELLOW}{rank_str}{C.RESET}",
            f"Hoa hồng Ref  : {safe_int(refs.get('share_pct'), 10)}% ({safe_int(refs.get('count'))} bạn bè)",
        ]
        draw_two_boxes("THÔNG TIN TÀI KHOẢN", acc_lines, "THU NHẬP & HIỆU SUẤT", earn_lines, W, C.CYAN, C.GREEN)
        print()

        by_net = earn.get("by_network") or []
        if by_net:
            net_chips = [
                f"{C.BOLD}{safe_str(n.get('platform')):<10}{C.RESET} {C.GREEN}{fmt_money(n.get('sum'))}{C.RESET} ({safe_int(n.get('count'))})"
                for n in by_net[:8]
            ]
            net_rows = ["  |  ".join(net_chips[:4])]
            if len(net_chips) > 4:
                net_rows.append("  |  ".join(net_chips[4:8]))
            draw_box("DOANH THU THEO MẠNG XÃ HỘI", net_rows, W, C.BLUE)
            print()

        recent_lines = []
        for h in history[:5]:
            recent_lines.append(
                f"[{safe_str(h.get('at'))[:16]}] {C.BOLD}{safe_str(h.get('platform')):<10}{C.RESET} "
                f"{C.GREEN}{fmt_money(h.get('reward')):<9}{C.RESET} "
                f"{truncate_plain(safe_str(h.get('label')) + ' ' + safe_str(h.get('target'), ''), W - 46)}"
            )
        if not recent_lines:
            recent_lines = [f"{C.DIM}Chưa có hoạt động gần đây.{C.RESET}"]
        draw_box("HOẠT ĐỘNG HOÀN THÀNH GẦN ĐÂY", recent_lines, W, C.MAGENTA)

    elif active_tab == "2":
        rows = [
            f"{C.BOLD}{'Nền tảng':<14} {'Username':<22} {'Trạng thái':<15} {'Số task':<9} {'Score / Cấp':<14} {'Liên kết lúc'}{C.RESET}",
            "─" * (W - 4),
        ]
        linked_map = {canonical_platform(safe_str(s.get("platform"), "")): s for s in socials}
        for item in PLATFORM_CATALOG:
            pkey = item["key"]
            pname = item["name"]
            s = linked_map.get(pkey)
            if s:
                st = safe_str(s.get("state"), "ok")
                st_raw = f"Mở khóa ({st})" if st == "ok" else st
                st_col = pad_right(f"{C.GREEN if st == 'ok' else C.YELLOW}{st_raw}{C.RESET}", 15)
                td = str(s.get("tasks_done")) if s.get("tasks_done") is not None else "-"
                sc = f"{s.get('grade')} ({s.get('score')})" if s.get("grade") else "-"
                rows.append(
                    f"{C.BOLD}{pname:<14}{C.RESET} "
                    f"{truncate_plain(safe_str(s.get('username')), 21):<22} "
                    f"{st_col} "
                    f"{td:<9} "
                    f"{sc:<14} "
                    f"{safe_str(s.get('linked_at'))[:19]}"
                )
            else:
                rows.append(
                    f"{C.DIM}{pname:<14} {'(Chưa liên kết)':<22} {'[Khóa]':<15} {'-':<9} {'-':<14} -{C.RESET}"
                )
        draw_box(f"TRẠNG THÁI {len(PLATFORM_CATALOG)} NỀN TẢNG PR.SOCIAL ({len(socials)} ĐÃ MỞ KHÓA)", rows, W, C.CYAN)

    elif active_tab == "3":
        flt_txt = f" (Đang lọc: {platform_display_name(platform_filter)})" if platform_filter else " (Tất cả nền tảng)"
        site_kinds = task_meta.get("site_kinds") or {}
        supported_list = ", ".join(sorted(site_kinds.keys())) if site_kinds else "-"
        rows = [
            f"Hỗ trợ API-Check: {C.CYAN}{truncate_plain(supported_list, W - 24)}{C.RESET}",
        ]
        active_now = task_meta.get("active")
        if isinstance(active_now, dict) and (active_now.get("order_id") or active_now.get("id")):
            act_id = active_now.get("order_id") or active_now.get("id")
            rows.append(
                f"{C.YELLOW}[!] Nhiệm vụ đang dở dang:{C.RESET} #{act_id} "
                f"({safe_str(active_now.get('platform'))} - {safe_str(active_now.get('label'))}) — nhấn [D] để tiếp tục/hủy"
            )
        rows.extend([
            "─" * (W - 4),
            f"{C.BOLD}{'ID':<10} {'Nền tảng':<11} {'Thưởng':<10} {'Còn':<6} {'Chế độ':<14} {'Mô tả nhiệm vụ & Mục tiêu'}{C.RESET}",
            "─" * (W - 4),
        ])
        if not tasks:
            rows.append(f"{C.DIM}Không có nhiệm vụ Web nào khả dụng (hãy kiểm tra Cookie hoặc xóa bộ lọc [F]).{C.RESET}")
        else:
            for t in tasks[:20]:
                desc = f"{safe_str(t.get('label'))} {safe_str(t.get('target'), '')}".strip()
                plat_l = canonical_platform(safe_str(t.get("platform"), ""))
                act_l = safe_str(t.get("action"), "").lower()
                if t.get("locked"):
                    chk_badge = pad_right(f"{C.RED}[KHÓA]{C.RESET}", 14)
                elif plat_l == "instagram" and act_l == "follow" and ig_client and ig_client.is_configured:
                    chk_badge = pad_right(f"{C.MAGENTA}AUTO-IG{C.RESET}", 14)
                elif plat_l == "twitter" and act_l == "follow" and x_client and x_client.is_configured:
                    chk_badge = pad_right(f"{C.CYAN}AUTO-X{C.RESET}", 14)
                elif plat_l == "github" and act_l in ("follow", "star", "fork", "") and gh_client and gh_client.is_configured:
                    chk_badge = pad_right(f"{C.BLUE}AUTO-GH{C.RESET}", 14)
                elif plat_l == "tiktok" and act_l in ("follow", "like", "digg", "") and tt_client and tt_client.is_configured:
                    chk_badge = pad_right(f"{C.YELLOW}CAMOUFOX-TT{C.RESET}", 14)
                elif plat_l == "linkedin" and act_l in ("follow", "") and li_client and li_client.is_configured:
                    li_auto_s = parse_bool((cfg or {}).get("li_auto_screenshot", "true"), True)
                    if USING_CAMOUFOX and li_auto_s:
                        chk_badge = pad_right(f"{C.BLUE}AUTO-LI+SHOT{C.RESET}", 14)
                    else:
                        chk_badge = pad_right(f"{C.BLUE}AUTO-LI{C.RESET}", 14)
                elif t.get("api_check"):
                    chk_badge = pad_right(f"{C.GREEN}API-CHECK{C.RESET}", 14)
                else:
                    chk_badge = pad_right(f"{C.DIM}Ảnh chụp{C.RESET}", 14)
                lvl_tag = f"[Lv{t.get('level')}] " if t.get("level") else ""
                rows.append(
                    f"#{truncate_plain(safe_str(t.get('id')), 8):<9} "
                    f"{C.BOLD}{safe_str(t.get('platform')):<11}{C.RESET} "
                    f"{C.GREEN}{fmt_money(t.get('reward')):<10}{C.RESET} "
                    f"{safe_int(t.get('left')):<6} "
                    f"{chk_badge}"
                    f"{truncate_plain(lvl_tag + desc, W - 59)}"
                )
            if len(tasks) > 20:
                rows.append(f"{C.DIM}... và còn {len(tasks) - 20} nhiệm vụ khác.{C.RESET}")
        rows.append("")
        rows.append(
            f"{C.YELLOW}Thao tác:{C.RESET} [N] Chạy hàng loạt (ig=10, li=5, tt=15...)  |  "
            f"[D] Làm 1 nhiệm vụ  |  [P] Đổi trang  |  [F] Lọc MXH"
        )
        draw_box(f"DANH SÁCH NHIỆM VỤ WEB CABINET{flt_txt}", rows, W, C.GREEN)

    elif active_tab == "4":
        hist_rows = [
            f"{C.BOLD}{'Thời gian':<18} {'Nền tảng':<11} {'Thưởng':<10} {'Trạng thái':<11} {'Chi tiết'}{C.RESET}",
            "─" * (W - 4),
        ]
        if not history:
            hist_rows.append(f"{C.DIM}Chưa có lịch sử nhiệm vụ.{C.RESET}")
        else:
            for h in history[:10]:
                desc = f"{safe_str(h.get('label'))} {safe_str(h.get('target'), '')}".strip()
                hist_rows.append(
                    f"{safe_str(h.get('at'))[:17]:<18} "
                    f"{safe_str(h.get('platform')):<11} "
                    f"{C.GREEN}{fmt_money(h.get('reward')):<10}{C.RESET} "
                    f"{safe_str(h.get('status')):<11} "
                    f"{truncate_plain(desc, W - 57)}"
                )
        draw_box("LỊCH SỬ NHIỆM VỤ GẦN ĐÂY", hist_rows, W, C.BLUE)
        print()

        lb_rows = [
            f"{C.BOLD}{'Hạng':<8} {'Thành viên':<28} {'Số nhiệm vụ tuần này'}{C.RESET}",
            "─" * (W - 4),
        ]
        top_list = lb.get("rows") or []
        if not top_list:
            lb_rows.append(f"{C.DIM}Chưa có dữ liệu bảng xếp hạng.{C.RESET}")
        else:
            for r in top_list[:10]:
                if not isinstance(r, dict):
                    continue
                mark = f" {C.YELLOW}<-- BẠN{C.RESET}" if r.get("me") else ""
                lb_rows.append(
                    f"#{safe_int(r.get('place')):<7} "
                    f"{safe_str(r.get('name')):<28} "
                    f"{safe_int(r.get('count') or r.get('tasks'))}{mark}"
                )
        draw_box("BẢNG XẾP HẠNG TOP WORKERS", lb_rows, W, C.YELLOW)

    elif active_tab == "5":
        addrs = wallet.get("addresses") or {}
        w_lines = [
            f"Số dư hiện tại : {C.BOLD}{C.GREEN}{fmt_money(wallet.get('balance'))}{C.RESET}   "
            f"|  Phí rút: {safe_float(wallet.get('fee_pct'))}%  |  Giữ lệnh: {safe_int(wallet.get('hold_minutes'))} phút",
            "─" * (W - 4),
        ]
        if addrs:
            for m_id, info in addrs.items():
                if isinstance(info, dict):
                    w_lines.append(
                        f"• {C.BOLD}{m_id:<12}{C.RESET}: {C.CYAN}{safe_str(info.get('address'))}{C.RESET} "
                        f"(Thêm lúc: {safe_str(info.get('since'))})"
                    )
                else:
                    w_lines.append(f"• {C.BOLD}{m_id:<12}{C.RESET}: {C.CYAN}{safe_str(info)}{C.RESET}")
        else:
            w_lines.append(f"{C.DIM}Chưa có địa chỉ ví đã lưu trên tài khoản.{C.RESET}")

        payouts = wallet.get("payouts") or []
        if payouts:
            w_lines.append("")
            w_lines.append(f"{C.BOLD}Lịch sử rút tiền gần nhất:{C.RESET}")
            for p in payouts[:5]:
                if not isinstance(p, dict):
                    continue
                w_lines.append(
                    f"  #{p.get('n')} | {safe_str(p.get('at'))[:19]} | {safe_str(p.get('method')):<10} | "
                    f"{C.GREEN}{fmt_money(p.get('amount'))}{C.RESET} -> {safe_str(p.get('address'))} [{safe_str(p.get('state'))}]"
                )
        w_lines.append("")
        w_lines.append(f"{C.YELLOW}Thao tác ví:{C.RESET} [W] Tạo lệnh rút tiền (/api/wallet/withdraw)")
        draw_box("VÍ ĐÃ LIÊN KẾT & LỊCH SỬ RÚT TIỀN", w_lines, W, C.GREEN)
        print()

        ref_lines = [
            f"Mã giới thiệu : {C.BOLD}{C.CYAN}{safe_str(refs.get('ref_code'))}{C.RESET}   "
            f"|  Hoa hồng: {C.YELLOW}{safe_int(refs.get('share_pct'), 10)}%{C.RESET}",
            f"Link mời      : {safe_str(refs.get('ref_link'))}",
            f"Tổng bạn bè   : {safe_int(refs.get('count'))} (Đang hoạt động: {safe_int(refs.get('working'))})   "
            f"|  Thu nhập Ref: {C.GREEN}{fmt_money(refs.get('earned'))}{C.RESET}",
        ]
        draw_box("CHƯƠNG TRÌNH GIỚI THIỆU (REFERRALS)", ref_lines, W, C.CYAN)

    elif active_tab == "6":
        if logger is None:
            draw_box("NHẬT KÝ PHIÊN", [f"{C.DIM}Chưa khởi tạo bộ ghi nhật ký.{C.RESET}"], W, C.MAGENTA)
        else:
            st = logger.summarize()
            s_left = [
                f"Tổng bản ghi  : {C.BOLD}{st['total']}{C.RESET}  (Hôm nay duyệt: {C.GREEN}{st['today_approved']}{C.RESET})",
                f"Đã duyệt      : {C.GREEN}{st['approved']}{C.RESET}  |  Auto OK: {C.CYAN}{st['auto_ok']}{C.RESET}",
                f"Đang đợi/Ảnh  : {C.YELLOW}{st['queued']} / {st['submitted']}{C.RESET}  |  Bỏ qua/Lỗi: {C.RED}{st['skipped']}{C.RESET}",
                f"Thực duyệt    : {C.BOLD}{C.GREEN}{fmt_money(st['earned_usd'])}{C.RESET}  (Hôm nay: {fmt_money(st['today_earned_usd'])})",
                f"Chờ duyệt     : {C.YELLOW}{fmt_money(st['pending_usd'])}{C.RESET}",
            ]
            by_p = st.get("by_platform") or {}
            s_right: List[str] = []
            for pk, pv in sorted(by_p.items(), key=lambda x: (-x[1]["earned"], -x[1]["done"]))[:5]:
                s_right.append(
                    f"{platform_short_name(pk):<5} Xong:{pv['done']:<4} Bỏ:{pv['skipped']:<3} "
                    f"Thực:{C.GREEN}{fmt_money(pv['earned'])}{C.RESET}"
                )
            if not s_right:
                s_right = [f"{C.DIM}Chưa có dữ liệu nền tảng.{C.RESET}"]
            draw_two_boxes("TỔNG KẾT NHẬT KÝ CỤC BỘ", s_left, "THEO NỀN TẢNG (TOP 5)", s_right, W, C.MAGENTA, C.BLUE)
            print()

            recent = logger.read_recent(limit=12)
            l_rows = [
                f"{C.BOLD}{'Thời gian':<18} {'ID':<9} {'MXH':<6} {'Hành động':<10} {'Trạng thái':<11} {'Thưởng':<10} {'Ghi chú'}{C.RESET}",
                "─" * (W - 4),
            ]
            if not recent:
                l_rows.append(f"{C.DIM}Chưa có bản ghi nào trong {logger.path.name}.{C.RESET}")
            else:
                for e in recent:
                    e_st = safe_str(e.get("status"), "-")
                    st_col = (
                        f"{C.GREEN}{e_st:<11}{C.RESET}"
                        if e_st == "approved"
                        else f"{C.CYAN}{e_st:<11}{C.RESET}"
                        if e_st in ("queued", "submitted")
                        else f"{C.YELLOW}{e_st:<11}{C.RESET}"
                    )
                    rw_show = safe_float(e.get("reward_usd")) or safe_float(e.get("pending_usd"))
                    l_rows.append(
                        f"{safe_str(e.get('at'))[:17]:<18} "
                        f"#{truncate_plain(safe_str(e.get('task_id')), 7):<8} "
                        f"{platform_short_name(safe_str(e.get('platform'))):<6} "
                        f"{truncate_plain(safe_str(e.get('action')), 9):<10} "
                        f"{st_col} "
                        f"{fmt_money(rw_show):<10} "
                        f"{truncate_plain(safe_str(e.get('detail') or e.get('target'), ''), W - 72)}"
                    )
            l_rows.append("")
            l_rows.append(f"{C.YELLOW}File:{C.RESET} {logger.path.name}  |  Nhấn [E] để xuất toàn bộ ra CSV (mở được bằng Excel)")
            draw_box("NHẬT KÝ THỰC THI GẦN NHẤT", l_rows, W, C.CYAN)

    print()
    print(
        f"  {C.BOLD}Điều khiển:{C.RESET} "
        f"[1-6] Tab | [N] Nhận đơn | [D] 1 Task | [I] IG | [X] X | [G] GH | [T] TT | [L] LI | [K] PR | "
        f"[H] Check | [S] Cài đặt | [E] CSV | [R] Mới | [A] Auto | [J] JSON | [0] Thoát"
    )


# ============================================================================
# PHÂN TÍCH CHỈ TIÊU ĐA NỀN TẢNG & ĐIỀU PHỐI HÀNG ĐỢI THÔNG MINH
# ============================================================================

def normalize_platform_filter(raw: str) -> Set[str]:
    cleaned = (raw or "").strip().lower()
    if cleaned in ("", "all", "*", "tất cả", "tat ca", "all platforms"):
        return set()
    parts = {canonical_platform(p.strip()) for p in cleaned.split(",") if p.strip()}
    if not parts or parts & {"all", "*", "tất cả", "tat ca"}:
        return set()
    return parts


def parse_platform_quota_spec(
    raw_spec: str,
    unlocked_platforms: List[str],
) -> Tuple[Dict[str, int], List[str], bool]:
    unlocked_set = {canonical_platform(p) for p in unlocked_platforms}
    warnings: List[str] = []
    quotas: Dict[str, int] = {}
    s = (raw_spec or "").strip()

    if not s or s.lower() in ("all", "*", "tất cả", "tat ca"):
        for p in unlocked_platforms:
            quotas[canonical_platform(p)] = 0
        return quotas, warnings, False

    m_all = re.match(r"^(?:all|\*|tất cả|tat ca)\s*[:=]\s*(\d+)$", s, re.IGNORECASE)
    if m_all:
        q_val = max(0, int(m_all.group(1)))
        if q_val == 0:
            warnings.append("Chỉ tiêu all=0 nghĩa là 0 đơn -> Tự động chuyển về không giới hạn.")
        for p in unlocked_platforms:
            quotas[canonical_platform(p)] = q_val
        return quotas, warnings, False

    tokens = [tok.strip() for tok in re.split(r"[,;\s]+", s) if tok.strip()]
    has_explicit_num = False
    bare_plats: List[str] = []

    for tok in tokens:
        if "=" in tok or ":" in tok:
            sep = "=" if "=" in tok else ":"
            k_raw, v_raw = tok.split(sep, 1)
            pkey = canonical_platform(k_raw)
            if not pkey:
                continue
            if pkey not in unlocked_set:
                warnings.append(f"Bỏ qua {platform_display_name(pkey)} ({pkey}) vì chưa liên kết trên PR.SOCIAL (đang khóa).")
                continue
            v_clean = v_raw.strip().lower()
            if v_clean in ("", "inf", "unlimited", "max", "*"):
                q_num = 0
            else:
                q_num = safe_int(v_clean, -1)
                if q_num < 0:
                    warnings.append(f"Giá trị '{v_raw}' cho {platform_display_name(pkey)} không hợp lệ -> đặt không giới hạn.")
                    q_num = 0
                elif q_num == 0:
                    warnings.append(f"Đã loại bỏ {platform_display_name(pkey)} (chỉ tiêu = 0).")
                    quotas.pop(pkey, None)
                    continue
            quotas[pkey] = q_num
            has_explicit_num = True
        else:
            pkey = canonical_platform(tok)
            if not pkey:
                continue
            if pkey not in unlocked_set:
                warnings.append(f"Bỏ qua {platform_display_name(pkey)} ({pkey}) vì chưa liên kết trên PR.SOCIAL (đang khóa).")
                continue
            quotas[pkey] = 0
            bare_plats.append(pkey)

    if bare_plats and has_explicit_num:
        names = ", ".join(platform_display_name(p) for p in bare_plats)
        warnings.append(f"Lưu ý: {names} không ghi số nên mặc định chạy không giới hạn (∞).")

    ask_interactive = bool(bare_plats) and not has_explicit_num
    return quotas, warnings, ask_interactive


def format_quota_plan(quotas: Dict[str, int]) -> str:
    if not quotas:
        return "(Không có nền tảng nào)"
    parts = []
    for pkey, limit in quotas.items():
        lim_str = str(limit) if limit > 0 else "∞"
        parts.append(f"{platform_display_name(pkey)}={lim_str}")
    return ", ".join(parts)


def format_live_quota_bar(
    quotas: Dict[str, int],
    plat_stats: Dict[str, Dict[str, Any]],
    paused_plats: Set[str],
) -> str:
    parts = []
    for pkey, limit in quotas.items():
        done = plat_stats.get(pkey, {}).get("completed", 0)
        short = platform_short_name(pkey)
        if pkey in paused_plats:
            parts.append(f"{C.RED}{short}[TẠM DỪNG]{C.RESET}")
        elif limit > 0 and done >= limit:
            parts.append(f"{C.GREEN}{short}[{done}/{limit}✓]{C.RESET}")
        elif limit > 0:
            parts.append(f"{C.CYAN}{short}[{done}/{limit}]{C.RESET}")
        else:
            parts.append(f"{C.CYAN}{short}[{done}/∞]{C.RESET}")
    return " | ".join(parts)


def find_social_account(socials: List[Dict[str, Any]], platform: str) -> Optional[Dict[str, Any]]:
    plat = canonical_platform(platform)
    valid = [
        s for s in socials
        if canonical_platform(safe_str(s.get("platform"), "")) == plat and s.get("state") == "ok"
    ]
    if valid:
        return valid[0]
    any_acc = [s for s in socials if canonical_platform(safe_str(s.get("platform"), "")) == plat]
    return any_acc[0] if any_acc else None


def resolve_start_payload(
    client: PRSocialWebClient,
    start_res: Dict[str, Any],
    fallback_target: str = "",
) -> Dict[str, Any]:
    comp = start_res.get("completion") or {}
    task_obj = start_res.get("task") or {}
    comp_id = comp.get("id")
    target_url = (
        task_obj.get("target_url")
        or comp.get("target_url")
        or (fallback_target if fallback_target.startswith("http") else "")
    )
    target_username = safe_str(task_obj.get("target_username") or comp.get("target_username"), "")
    assigned_comment = comp.get("assigned_comment")
    submit_after_sec = safe_int(start_res.get("submit_after_sec"), 5)
    attempts_max = safe_int(start_res.get("attempts_max"), 5)

    if not target_url and comp_id:
        detail = client.get_my_task_detail(comp_id)
        rows = ((detail.get("page") or detail).get("list") or {}).get("rows") or []
        matched = next((r for r in rows if str(r.get("id")) == str(comp_id)), None)
        if matched:
            target_url = matched.get("target_url") or target_url
            assigned_comment = matched.get("comment") or assigned_comment

    return {
        "completion_id": comp_id,
        "target_url": target_url,
        "target_username": target_username,
        "assigned_comment": assigned_comment,
        "submit_after_sec": max(1, submit_after_sec),
        "attempts_max": max(1, attempts_max),
    }


def countdown_wait(seconds: float, message: str = "Chờ cooldown") -> None:
    sec = max(0.0, float(seconds))
    if sec <= 0:
        return
    whole = int(sec)
    frac = sec - whole
    if frac > 0.05:
        sys.stdout.write(f"\r  {C.DIM}{message}: còn {sec:.1f}s...{C.RESET}   ")
        sys.stdout.flush()
        time.sleep(frac)
    for rem in range(whole, 0, -1):
        sys.stdout.write(f"\r  {C.DIM}{message}: còn {rem}s...{C.RESET}   ")
        sys.stdout.flush()
        time.sleep(1)
    sys.stdout.write("\r" + (" " * 74) + "\r")
    sys.stdout.flush()


def jitter_delay(base_seconds: int) -> float:
    """Tạo độ trễ ngẫu nhiên ±25% quanh base_seconds để tránh nhịp request cứng nhắc."""
    if base_seconds <= 0:
        return 0.0
    low = max(0.5, base_seconds * 0.75)
    high = base_seconds * 1.25
    return round(random.uniform(low, high), 1)


def poll_api_check_with_retries(
    client: PRSocialWebClient,
    task_id: Any,
    attempts_max: int = 3,
    retry_interval: int = 3,
) -> Dict[str, Any]:
    last_res: Dict[str, Any] = {}
    for attempt in range(1, max(1, attempts_max) + 1):
        print(f"  {C.DIM}-> Gọi api-check #{task_id} (lần {attempt}/{attempts_max})...{C.RESET}")
        chk = client.task_api_check(task_id)
        last_res = chk

        if chk.get("approved") is True:
            return {
                "outcome": "approved",
                "reward": chk.get("reward"),
                "balance": chk.get("balance"),
                "raw": chk,
            }

        if safe_str(chk.get("code"), "").lower() == "queued":
            return {
                "outcome": "queued",
                "wait_min": safe_int(chk.get("wait_min"), 0),
                "account": safe_str(chk.get("account"), ""),
                "raw": chk,
            }

        st_code = safe_int(chk.get("status_code"), 0)
        if st_code == 401:
            return {"outcome": "auth_expired", "raw": chk}

        if st_code == 429 and attempt < attempts_max:
            time.sleep(min(12.0, retry_interval * 2.0))
            continue

        if chk.get("ok") is False and st_code in (400, 403, 404):
            return {"outcome": "failed", "raw": chk}

        if attempt < attempts_max:
            time.sleep(retry_interval)

    if last_res.get("found") is False:
        return {"outcome": "not_found", "raw": last_res}
    return {"outcome": "failed", "raw": last_res}


def try_auto_instagram_follow(
    ig_client: Optional[InstagramWebClient],
    target_url: str,
    fallback_target: str = "",
    out_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not ig_client or not ig_client.is_configured:
        return False, "Chưa cấu hình Instagram Cookie"
    ig_user = extract_instagram_username(target_url, fallback_target)
    if not ig_user:
        return False, f"Không trích xuất được username Instagram từ '{target_url or fallback_target}'"

    print(f"  {C.MAGENTA}[IG AUTO-FOLLOW]{C.RESET} Đang gửi lệnh theo dõi @{ig_user} (usePolarisFollowMutation)...")
    res = ig_client.follow_username(ig_user)
    if out_meta is not None:
        out_meta.update(res)
    if res.get("ok"):
        state_txt = "Đã gửi yêu cầu theo dõi (tài khoản riêng tư)" if res.get("outgoing_request") else "following=true"
        return True, f"Đã theo dõi @{res.get('username', ig_user)} (ID: {res.get('target_user_id')}, {state_txt})"
    return False, safe_str(res.get("error"), "Lỗi theo dõi Instagram")


def try_auto_x_follow(
    x_client: Optional[XWebClient],
    target_url: str,
    fallback_target: str = "",
    out_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not x_client or not x_client.is_configured:
        return False, "Chưa cấu hình X Cookie"
    x_user = extract_x_username(target_url, fallback_target)
    if not x_user:
        return False, f"Không trích xuất được username X từ '{target_url or fallback_target}'"

    print(f"  {C.CYAN}[X AUTO-FOLLOW]{C.RESET} Đang gửi lệnh theo dõi @{x_user}...")
    res = x_client.follow_username(x_user)
    if out_meta is not None:
        out_meta.update(res)
    if res.get("ok"):
        already_note = " (đã theo dõi trước đó)" if res.get("already_done") else ""
        return True, f"Đã theo dõi @{res.get('username', x_user)} trên X (ID: {res.get('target_user_id')}){already_note}"
    return False, safe_str(res.get("error"), "Lỗi theo dõi X/Twitter")


def try_auto_github_action(
    gh_client: Optional[GitHubWebClient],
    action: str,
    target_url: str,
    fallback_target: str = "",
    out_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not gh_client or not gh_client.is_configured:
        return False, "Chưa cấu hình GitHub Cookie/Token"
    owner, repo = extract_github_target(target_url, fallback_target)
    if not owner:
        return False, f"Không trích xuất được mục tiêu GitHub từ '{target_url or fallback_target}'"

    disp_target = f"{owner}/{repo}" if repo else f"@{owner}"
    disp_act = (action or ("star" if repo else "follow")).upper()
    print(f"  {C.BLUE}[GITHUB AUTO-{disp_act}]{C.RESET} Đang thực hiện {disp_act} cho {disp_target}...")
    res = gh_client.execute_task(action, target_url, fallback_target)
    if out_meta is not None:
        out_meta.update(res)
    if res.get("ok"):
        already_note = " (đã thực hiện trước đó)" if res.get("already_done") else ""
        return True, f"Đã hoàn thành GitHub {safe_str(res.get('action'), disp_act).upper()}: {res.get('target', disp_target)}{already_note}"
    return False, safe_str(res.get("error"), "Lỗi thực hiện nhiệm vụ GitHub")


def try_auto_tiktok_action(
    tt_client: Optional[TikTokWebClient],
    action: str,
    target_url: str,
    fallback_target: str = "",
    out_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not tt_client or not tt_client.is_configured:
        return False, "Chưa cấu hình TikTok Cookie"

    act = (action or "").strip().lower()
    if not act:
        act = "like" if (extract_tiktok_video_id(target_url, fallback_target) or is_tiktok_short_url(target_url)) else "follow"

    if act in ("like", "digg"):
        vid = extract_tiktok_video_id(target_url, fallback_target) or target_url or fallback_target
        print(f"  {C.YELLOW}[TIKTOK CAMOUFOX-LIKE]{C.RESET} Đang thả tim video TikTok ({vid})...")
    else:
        tt_user = extract_tiktok_username(target_url, fallback_target)
        if not tt_user:
            return False, f"Không trích xuất được username TikTok từ '{target_url or fallback_target}'"
        print(f"  {C.YELLOW}[TIKTOK CAMOUFOX-FOLLOW]{C.RESET} Đang theo dõi @{tt_user} trên trình duyệt Camoufox...")

    res = tt_client.execute_task(act, target_url, fallback_target)
    if out_meta is not None:
        out_meta.update(res)
    if res.get("ok"):
        via_tag = f" [{res.get('via')}]" if res.get("via") else ""
        if safe_str(res.get("action")) == "like":
            return True, f"Đã thả tim video TikTok (ID: {res.get('target')}){via_tag}"
        return True, f"Đã theo dõi @{res.get('username')} trên TikTok (ID: {res.get('target_user_id')}){via_tag}"
    return False, safe_str(res.get("error"), "Lỗi thực hiện nhiệm vụ TikTok")


def try_auto_linkedin_action(
    li_client: Optional[LinkedInWebClient],
    action: str,
    target_url: str,
    fallback_target: str = "",
    task_id: str = "",
    take_screenshot: bool = True,
    out_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not li_client or not li_client.is_configured:
        return False, "Chưa cấu hình LinkedIn Cookie"
    kind, slug, canonical_url = extract_linkedin_target(target_url, fallback_target)
    if not canonical_url:
        return False, f"Không trích xuất được mục tiêu LinkedIn từ '{target_url or fallback_target}'"

    shot_tag = "+Chụp ảnh" if (USING_CAMOUFOX and take_screenshot) else ""
    print(f"  {C.BLUE}[LINKEDIN AUTO-FOLLOW{shot_tag}]{C.RESET} Đang theo dõi {slug or canonical_url}...")
    res = li_client.execute_task(
        action,
        target_url,
        fallback_target=fallback_target,
        task_id=task_id,
        take_screenshot=take_screenshot,
    )
    if out_meta is not None:
        out_meta.update(res)
    if res.get("ok"):
        via_tag = f" [{res.get('via')}]" if res.get("via") else ""
        shot_note = " + đã chụp ảnh minh chứng" if res.get("screenshot_path") else ""
        return True, f"Đã theo dõi LinkedIn ({res.get('target', slug)}){via_tag}{shot_note}"
    return False, safe_str(res.get("error"), "Lỗi thực hiện nhiệm vụ LinkedIn")


def _pop_best_candidate_from_pool(
    pool: List[Dict[str, Any]],
    allowed_plats: Set[str],
    preferred_plat: str = "",
    sort_by_reward: bool = True,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Chọn nhiệm vụ tốt nhất trong pool thỏa mãn allowed_plats.
    - Ưu tiên preferred_plat (khi chạy chế độ xoay vòng round-robin).
    - Nếu sort_by_reward=True, luôn chọn nhiệm vụ có thưởng cao nhất trong nhóm phù hợp.
    - TUYỆT ĐỐI không trả về nhiệm vụ ngoài allowed_plats.
    """
    if not pool:
        return None, pool

    def _pick_index(indices: List[int]) -> int:
        if not sort_by_reward or len(indices) == 1:
            return indices[0]
        return max(indices, key=lambda idx: safe_float(pool[idx].get("reward"), 0.0))

    if preferred_plat:
        pref_indices = [
            idx for idx, item in enumerate(pool)
            if canonical_platform(safe_str(item.get("platform"), "")) == preferred_plat
            and (not allowed_plats or preferred_plat in allowed_plats)
        ]
        if pref_indices:
            return pool.pop(_pick_index(pref_indices)), pool

    allowed_indices = [
        idx for idx, item in enumerate(pool)
        if not allowed_plats or canonical_platform(safe_str(item.get("platform"), "")) in allowed_plats
    ]
    if allowed_indices:
        return pool.pop(_pick_index(allowed_indices)), pool

    return None, pool



def _iter_hourly_rows(hourly: Any, platforms: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    wanted = {canonical_platform(p) for p in (platforms or set()) if p}
    rows: List[Dict[str, Any]] = []
    for row in (hourly or []):
        if not isinstance(row, dict):
            continue
        p = canonical_platform(safe_str(row.get("platform"), ""))
        if wanted and p not in wanted:
            continue
        rows.append(row)
    return rows


def _format_hourly_reason(hourly: Any, platforms: Optional[Set[str]] = None) -> str:
    for row in _iter_hourly_rows(hourly, platforms):
        p = canonical_platform(safe_str(row.get("platform"), ""))
        a = safe_str(row.get("action"), "task") or "task"
        lim = safe_int(row.get("limit"), 0)
        rm = max(0, safe_int(row.get("retry_min"), 0))
        if lim > 0 or rm > 0:
            left = fmt_duration(rm * 60) if rm > 0 else "lát nữa"
            return f" | Giới hạn {p}:{a} {lim}/giờ, server báo thử lại sau ~{left}"
    return ""


def _extract_hourly_cooldowns(hourly: Any, platforms: Optional[Set[str]] = None, default_sec: int = 3600) -> Dict[str, int]:
    """Lấy cooldown (giây) theo platform từ hourly_limit của server."""
    cooldowns: Dict[str, int] = {}
    rows = _iter_hourly_rows(hourly, platforms) or _iter_hourly_rows(hourly, None)
    for row in rows:
        p = canonical_platform(safe_str(row.get("platform"), ""))
        if not p:
            continue
        rm = max(0, safe_int(row.get("retry_min"), 0))
        lim = safe_int(row.get("limit"), 0)
        if rm > 0:
            sec = max(60, rm * 60)
        elif lim > 0:
            sec = default_sec
        else:
            continue
        cooldowns[p] = max(cooldowns.get(p, 0), sec)
    if not cooldowns:
        for p in [canonical_platform(x) for x in (platforms or set()) if x]:
            cooldowns[p] = default_sec
    return cooldowns


def _format_pending_targets(
    quotas: Dict[str, int],
    plat_stats: Dict[str, Dict[str, Any]],
    active_plats: Set[str],
) -> str:
    return ", ".join(
        f"{platform_short_name(pk)}[{plat_stats[pk]['completed']}/{quotas[pk]}]"
        for pk in active_plats
    )


def _wait_for_more_tasks(
    client: PRSocialWebClient,
    quotas: Dict[str, int],
    plat_stats: Dict[str, Dict[str, Any]],
    active_plats: Set[str],
    preferred_plat: str,
    sort_mode: str,
    candidate_pool: List[Dict[str, Any]],
    tried_ids: Set[str],
    blocked_ids: Set[str],
    cooldown_until: Optional[Dict[str, float]] = None,
) -> Dict[str, int]:
    wait_sec_no_task = 3
    reason_extra = ""
    hourly_rows: List[Dict[str, Any]] = []
    try:
        probe_plat = preferred_plat or (sorted(active_plats)[0] if len(active_plats) == 1 else "")
        probe = client.fetch_tasks_list(page=1, platform=probe_plat, sort=sort_mode)
        hourly_rows = list(probe.get("hourly") or [])
        reason_extra = _format_hourly_reason(hourly_rows, active_plats)
        # N?u probe chung kh?ng c? reason theo platform ?ang ch?y, v?n th? l?y g?i ? hourly t?ng qu?t.
        if not reason_extra and hourly_rows:
            reason_extra = _format_hourly_reason(hourly_rows, None)
    except Exception:
        pass

    applied_cooldowns: Dict[str, int] = {}
    if hourly_rows:
        applied_cooldowns = _extract_hourly_cooldowns(hourly_rows, active_plats, default_sec=3600)
        now_ts = time.time()
        if cooldown_until is not None:
            for plat, sec in applied_cooldowns.items():
                if plat in active_plats:
                    cooldown_until[plat] = max(float(cooldown_until.get(plat, 0.0)), now_ts + sec)

    pending = _format_pending_targets(quotas, plat_stats, active_plats)
    if applied_cooldowns:
        affected = [p for p in active_plats if p in applied_cooldowns]
        other_plats = [p for p in active_plats if p not in applied_cooldowns]
        if other_plats:
            wait_sec = 3
            detail = ", ".join(
                f"{platform_short_name(p)} ch? {fmt_duration(applied_cooldowns.get(p, 3600))}" for p in affected
            ) or "theo gi?i h?n server"
            print(
                f"\n{C.YELLOW}[!] Tạm dừng nền tảng bị giới hạn giờ ({detail}){reason_extra}.{C.RESET} "
                f"{C.DIM}Sẽ tiếp tục nền tảng khác ({', '.join(platform_short_name(p) for p in other_plats)}) sau {fmt_duration(wait_sec)}... (Ctrl+C để dừng){C.RESET}"
            )
        else:
            wait_sec = min(applied_cooldowns.get(p, 3600) for p in affected) if affected else 3600
            wait_sec = max(30, safe_int(wait_sec, 3600))
            print(
                f"\n{C.YELLOW}[!] Tạm hết nhiệm vụ khả dụng cho các nền tảng còn thiếu chỉ tiêu "
                f"({pending}){reason_extra}.{C.RESET} {C.DIM}Tạm dừng task này và sẽ tiếp tục sau {fmt_duration(wait_sec)} theo yêu cầu web... (Ctrl+C để dừng){C.RESET}"
            )
        candidate_pool.clear()
        tried_ids.clear()
        if blocked_ids:
            tried_ids.update(blocked_ids)
        countdown_wait(wait_sec, message=f"Chờ {fmt_duration(wait_sec)} rồi tiếp tục (giới hạn theo giờ)")
        return applied_cooldowns

    print(
        f"\n{C.YELLOW}[!] Tạm hết nhiệm vụ khả dụng cho các nền tảng còn thiếu chỉ tiêu "
        f"({pending}){reason_extra}.{C.RESET} {C.DIM}Sẽ kiểm tra lại sau {fmt_duration(wait_sec_no_task)}... (Ctrl+C để dừng){C.RESET}"
    )
    candidate_pool.clear()
    tried_ids.clear()  # cho ph?p nh?n l?i c?c task t?m th?i h?t ch?/cooldown
    if blocked_ids:
        tried_ids.update(blocked_ids)  # gi? c?c task b? ch?n c? ? (vd IG kh?ng h? tr? auto)
    countdown_wait(wait_sec_no_task, message=f"Ch? {fmt_duration(wait_sec_no_task)} r?i qu?t nhi?m v? ti?p")
    return {}


def claim_next_valid_task(
    client: PRSocialWebClient,
    socials: List[Dict[str, Any]],
    site_kinds: Dict[str, Any],
    candidate_pool: List[Dict[str, Any]],
    tried_ids: Set[str],
    allowed_platforms: Optional[Set[str]] = None,
    preferred_platform: str = "",
    only_api_check: bool = False,
    max_pages_fetch: int = 12,
    min_reward: float = 0.0,
    sort_mode: str = "reward",
    skip_leveled: bool = False,
    auto_screenshot_platforms: Optional[Set[str]] = None,
    blocked_ids: Optional[Set[str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    pool = list(candidate_pool)
    pool_ids: Set[str] = {safe_str(item.get("id"), "") for item in pool if item.get("id")}
    allowed_plats = {canonical_platform(p) for p in (allowed_platforms or set()) if p}
    if allowed_platforms is not None and len(allowed_plats) == 0:
        return None, None, None, pool

    auto_shot_set = {canonical_platform(p) for p in (auto_screenshot_platforms or set()) if p}
    sort_by_reward = (sort_mode or "reward").lower() == "reward"
    next_page_to_fetch = 1
    total_pages_known = max_pages_fetch
    tried_next_refresh = False
    targeted_plats_queue: List[str] = sorted(allowed_plats) if len(allowed_plats) > 1 else []
    targeted_page_map: Dict[str, int] = {p: 1 for p in targeted_plats_queue}
    mixed_page_cap = 2 if targeted_plats_queue else max_pages_fetch

    while True:
        while True:
            cand, pool = _pop_best_candidate_from_pool(
                pool,
                allowed_plats,
                preferred_plat=preferred_platform,
                sort_by_reward=sort_by_reward,
            )
            if not cand:
                break
            tid = safe_str(cand.get("id"), "")
            pool_ids.discard(tid)
            if not tid or tid in tried_ids or (blocked_ids is not None and tid in blocked_ids):
                continue

            plat = canonical_platform(safe_str(cand.get("platform"), ""))
            act = safe_str(cand.get("action"), "").lower()
            if allowed_plats and plat not in allowed_plats:
                continue

            if cand.get("locked"):
                tried_ids.add(tid)
                continue
            if skip_leveled and cand.get("level"):
                tried_ids.add(tid)
                continue
            if min_reward > 0 and safe_float(cand.get("reward"), 0.0) < min_reward:
                tried_ids.add(tid)
                continue

            kind_key = f"{plat}:{act}"
            supports_api = bool(site_kinds.get(kind_key)) or bool(cand.get("api_check"))
            supports_auto_shot = (plat in auto_shot_set) and (act in ("follow", ""))
            if only_api_check and not supports_api and not supports_auto_shot:
                tried_ids.add(tid)
                continue

            # Đã tắt cơ chế Instagram thủ công: chỉ nhận task IG có auto (hiện tại: follow).
            ig_auto_actions = IG_AUTO_ACTIONS
            if plat == "instagram" and act not in ig_auto_actions:
                if blocked_ids is not None:
                    blocked_ids.add(tid)
                tried_ids.add(tid)
                continue

            acc = find_social_account(socials, plat)
            if not acc or not acc.get("id") or acc.get("state") != "ok":
                tried_ids.add(tid)
                continue

            tried_ids.add(tid)
            start_res = client.task_start(tid, int(acc["id"]))
            if start_res.get("ok"):
                cand["platform"] = plat
                cand["api_check"] = supports_api or bool(start_res.get("api_check_enabled"))
                return cand, acc, start_res, pool

            if safe_int(start_res.get("status_code"), 0) == 401:
                print(f"  {C.RED}[!] Cookie PR.SOCIAL đã hết hạn (HTTP 401) khi nhận đơn #{tid}.{C.RESET}")
                return None, None, {"auth_expired": True}, pool

            err_reason = safe_str(start_res.get("error") or start_res.get("code") or start_res.get("message"), "Lỗi nhận đơn")
            print(f"  {C.YELLOW}[Bỏ qua #{tid}]{C.RESET} {err_reason} -> Tự động lấy nhiệm vụ mới...")

        api_net_param = next(iter(allowed_plats)) if len(allowed_plats) == 1 else ""
        res: Dict[str, Any] = {}

        if next_page_to_fetch <= min(mixed_page_cap, total_pages_known):
            res = client.fetch_tasks_list(page=next_page_to_fetch, platform=api_net_param, sort=sort_mode)
            next_page_to_fetch += 1
        elif targeted_plats_queue:
            t_plat = targeted_plats_queue[0]
            t_pg = targeted_page_map.get(t_plat, 1)
            res = client.fetch_tasks_list(page=t_pg, platform=t_plat, sort=sort_mode)
            t_list = res.get("list") or {}
            t_pages = max(1, safe_int(t_list.get("pages"), 1))
            if t_pg >= min(4, t_pages) or not (t_list.get("rows") or []):
                targeted_plats_queue.pop(0)
            else:
                targeted_page_map[t_plat] = t_pg + 1
        elif not tried_next_refresh:
            tried_next_refresh = True
            res = client.fetch_tasks_list(page=1, platform=api_net_param, sort=sort_mode, next_flag=True)
        else:
            break

        list_obj = res.get("list") or {}
        if not targeted_plats_queue or next_page_to_fetch <= min(mixed_page_cap, total_pages_known):
            total_pages_known = max(1, safe_int(list_obj.get("pages"), 1))
        rows = list_obj.get("rows") or []
        if not rows:
            continue

        added_any = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            rtid = safe_str(r.get("id"), "")
            if not rtid or rtid in tried_ids or rtid in pool_ids:
                continue
            rplat = canonical_platform(safe_str(r.get("platform"), ""))
            ract = safe_str(r.get("action"), "")
            if allowed_plats and rplat not in allowed_plats:
                continue
            pool.append({
                "id": rtid,
                "platform": rplat,
                "action": ract,
                "label": safe_str(r.get("label"), f"{ract} on {rplat}"),
                "target": safe_str(r.get("target"), ""),
                "reward": safe_float(r.get("reward")),
                "left": safe_int(r.get("left")),
                "level": r.get("level"),
                "locked": bool(r.get("locked")),
                "api_check": bool(site_kinds.get(f"{rplat}:{ract.lower()}")),
            })
            pool_ids.add(rtid)
            added_any = True

        if not added_any and tried_next_refresh and not targeted_plats_queue:
            break

    return None, None, None, pool


def handle_existing_active_task(
    client: PRSocialWebClient,
    active: Optional[Dict[str, Any]],
    unattended: bool = False,
) -> str:
    if not active:
        return "cleared"
    act_oid = active.get("order_id") or active.get("id")
    if unattended:
        if act_oid:
            c_res = client.task_cancel(act_oid)
            if c_res.get("ok") or c_res.get("status_code") == 200:
                print(f"  {C.YELLOW}[Unattended]{C.RESET} Đã tự hủy nhiệm vụ dở #{act_oid}.")
                return "cleared"
            print(f"  {C.RED}[!] Không hủy được nhiệm vụ dở #{act_oid}: {json.dumps(c_res, ensure_ascii=False)}{C.RESET}")
            return "abort"
        return "cleared"

    print(
        f"\n{C.YELLOW}[!] Bạn đang có nhiệm vụ dở dang:{C.RESET} #{act_oid} "
        f"({safe_str(active.get('platform'))} - {safe_str(active.get('label'))})"
    )
    print("  [1] Tiếp tục hoàn thành nhiệm vụ đang dở này")
    print("  [2] Hủy nhiệm vụ cũ để nhận nhiệm vụ mới")
    print("  [0] Quay lại Dashboard")
    ch = input("Chọn hướng xử lý (mặc định 2): ").strip() or "2"
    if ch == "1":
        return "continue"
    if ch == "2":
        if act_oid:
            c_res = client.task_cancel(act_oid)
            ok_cancel = bool(c_res.get("ok") or c_res.get("status_code") == 200)
            if ok_cancel:
                print(f"  {C.GREEN}-> Đã hủy #{act_oid}.{C.RESET}")
                return "cleared"
            print(f"  {C.RED}[!] Lỗi hủy #{act_oid}: {json.dumps(c_res, ensure_ascii=False)}{C.RESET}")
            return "abort"
        return "cleared"
    return "abort"


# ============================================================================
# CHẾ ĐỘ [N]: NHẬN ĐƠN HÀNG LOẠT THÔNG MINH (SMART CIRCUIT BREAKER + LOGGING)
# ============================================================================

def run_continuous_order_queue(
    client: PRSocialWebClient,
    data: Dict[str, Any],
    default_platform: str = "",
    ig_client: Optional[InstagramWebClient] = None,
    x_client: Optional[XWebClient] = None,
    gh_client: Optional[GitHubWebClient] = None,
    tt_client: Optional[TikTokWebClient] = None,
    li_client: Optional[LinkedInWebClient] = None,
    cfg: Optional[Dict[str, str]] = None,
    config_path: Optional[Path] = None,
    logger: Optional[SessionLogger] = None,
    preset_plan: str = "",
    unattended_cli: bool = False,
    schedule_cli: str = "",
    api_only_cli: Optional[bool] = None,
    delay_cli: Optional[int] = None,
    max_orders_cli: Optional[int] = None,
    min_reward_cli: Optional[float] = None,
    max_fails_cli: Optional[int] = None,
    sort_cli: str = "",
) -> str:
    if not client.cookie:
        return "Chưa cấu hình Web Cookie. Hãy nhấn [K] để nhập Cookie trước."

    cfg_use = cfg if cfg is not None else default_config()
    sound_on = parse_bool(cfg_use.get("sound_alerts", "true"), True)
    skip_leveled = parse_bool(cfg_use.get("skip_leveled", "false"), False)
    min_reward = min_reward_cli if min_reward_cli is not None else max(0.0, safe_float(cfg_use.get("min_reward"), 0.0))
    max_consec_fail = max(1, max_fails_cli if max_fails_cli is not None else safe_int(cfg_use.get("max_consec_fail"), 3))
    sort_mode = sort_cli or cfg_use.get("task_sort", "reward") or "reward"
    default_delay = max(0, delay_cli if delay_cli is not None else safe_int(cfg_use.get("auto_delay_sec"), 3))

    print("\n" + "═" * 84)
    print(f"{C.BOLD}{C.GREEN}CHẾ ĐỘ CHẠY NHIỀU NHIỆM VỤ LIÊN TỤC (v{VERSION} — SMART CIRCUIT BREAKER){C.RESET}")
    print("═" * 84)

    norm_default_set = normalize_platform_filter(default_platform)
    norm_default_api = next(iter(norm_default_set)) if len(norm_default_set) == 1 else ""
    fresh_meta = client.fetch_tasks_meta(page=1, platform=norm_default_api, sort=sort_mode) or {}
    meta = data.get("task_meta") or {}
    site_kinds = {**(meta.get("site_kinds") or {}), **(fresh_meta.get("site_kinds") or {})}
    cooldown_sec = safe_int(fresh_meta.get("cooldown_sec"), safe_int(meta.get("cooldown_sec"), 5))
    attempts_max = safe_int(fresh_meta.get("attempts_max"), safe_int(meta.get("attempts_max"), 3))
    active_task = fresh_meta.get("active") or meta.get("active")

    raw_accounts = fresh_meta.get("accounts") or []
    socials = data.get("socials") or []
    if raw_accounts:
        socials = [
            {
                "id": a.get("id"),
                "platform": canonical_platform(safe_str(a.get("platform"), "")),
                "username": safe_str(a.get("username"), ""),
                "state": safe_str(a.get("state"), "ok"),
            }
            for a in raw_accounts
            if isinstance(a, dict)
        ]

    ok_accs = [s for s in socials if s.get("state") == "ok" and s.get("id")]
    if not ok_accs:
        return "Chưa có tài khoản mạng xã hội nào ở trạng thái 'ok' để nhận nhiệm vụ."

    unlocked_order: List[str] = []
    acc_by_plat: Dict[str, Dict[str, Any]] = {}
    for s in ok_accs:
        pk = canonical_platform(safe_str(s.get("platform"), ""))
        if pk and pk not in acc_by_plat:
            acc_by_plat[pk] = s
            unlocked_order.append(pk)

    li_auto_shot = parse_bool(cfg_use.get("li_auto_screenshot", "true"), True)
    li_keep_shot = parse_bool(cfg_use.get("li_keep_screenshots", "false"), False)
    auto_status_map = {
        "instagram": bool(ig_client and ig_client.is_configured),
        "twitter": bool(x_client and x_client.is_configured),
        "github": bool(gh_client and gh_client.is_configured),
        "tiktok": bool(tt_client and tt_client.is_configured and USING_CAMOUFOX),
        "linkedin": bool(li_client and li_client.is_configured and (USING_CAMOUFOX or not li_auto_shot)),
    }

    print(f"{C.BOLD}1. Trạng thái các nền tảng trên tài khoản của bạn:{C.RESET}")
    for pk in unlocked_order:
        u_name = acc_by_plat[pk].get("username", "")
        disp = platform_display_name(pk)
        if pk == "tiktok":
            if tt_client and tt_client.is_configured and USING_CAMOUFOX:
                mode_t = "Ngầm" if tt_client.headless else "Mở"
                tag = f"{C.GREEN}AUTO (Camoufox/{mode_t}){C.RESET}"
            elif tt_client and tt_client.is_configured and not USING_CAMOUFOX:
                tag = f"{C.RED}Thiếu Camoufox (pip install -U camoufox[geoip]){C.RESET}"
            else:
                tag = f"{C.YELLOW}Chưa Cookie Auto [T]{C.RESET}"
        elif pk == "linkedin":
            if li_client and li_client.is_configured and USING_CAMOUFOX:
                mode_l = "Ngầm" if li_client.headless else "Mở"
                shot_l = "+Ảnh" if li_auto_shot else ""
                tag = f"{C.GREEN}AUTO (Camoufox/{mode_l}{shot_l}){C.RESET}"
            elif li_client and li_client.is_configured and not USING_CAMOUFOX:
                tag = f"{C.YELLOW}HTTP Only (Thiếu Camoufox chụp ảnh){C.RESET}"
            else:
                tag = f"{C.YELLOW}Chưa Cookie Auto [L]{C.RESET}"
        elif pk in auto_status_map:
            tag = f"{C.GREEN}AUTO{C.RESET}" if auto_status_map[pk] else f"{C.YELLOW}Chưa Cookie Auto{C.RESET}"
        else:
            tag = f"{C.CYAN}Thủ công/API{C.RESET}"
        print(f"  {C.GREEN}[✓]{C.RESET} {C.BOLD}{disp:<12}{C.RESET} (@{u_name}) -> [{tag}]")

    locked_names = [item["name"] for item in PLATFORM_CATALOG if item["key"] not in acc_by_plat]
    if locked_names:
        print(f"  {C.DIM}[Khóa] {len(locked_names)} nền tảng chưa liên kết (tự bỏ qua): {', '.join(locked_names)}{C.RESET}")

    act_state = handle_existing_active_task(client, active_task, unattended=unattended_cli)
    if act_state == "abort":
        return "Đã dừng (có nhiệm vụ dở dang không hủy được hoặc người dùng chọn quay lại)."

    print("─" * 84)
    print(f"{C.BOLD}2. Setup chỉ tiêu số lượng nhiệm vụ cho từng nền tảng:{C.RESET}")
    print(f"  • Cú pháp nhanh: {C.CYAN}ig=10, li=5, tt=15, x=5, gh=20{C.RESET}  |  {C.CYAN}all=10{C.RESET}  |  {C.CYAN}setup{C.RESET}")
    saved_plan = cfg_use.get("last_batch_plan", "")
    if saved_plan:
        print(f"  • Gõ {C.YELLOW}last{C.RESET} để dùng lại chỉ tiêu gần nhất: {C.YELLOW}{saved_plan}{C.RESET}")

    default_input = preset_plan.strip()
    if not default_input and norm_default_set:
        default_input = ",".join(sorted(norm_default_set))

    if default_input:
        raw_plan = default_input
    elif unattended_cli:
        raw_plan = saved_plan or "all"
    else:
        raw_plan = input("Chỉ tiêu nhiệm vụ (Enter = tất cả không giới hạn) > ").strip()

    if raw_plan.lower() == "last" and saved_plan:
        raw_plan = saved_plan

    quotas: Dict[str, int] = {}
    if raw_plan.lower() == "setup" and not unattended_cli:
        print(f"  {C.DIM}(Nhập số nhiệm vụ tối đa: Enter = không giới hạn, 0 = bỏ qua){C.RESET}")
        for pk in unlocked_order:
            q_in = input(f"    - Chỉ tiêu {C.BOLD}{platform_display_name(pk)}{C.RESET} ({pk}): ").strip().lower()
            if q_in in ("", "inf", "unlimited", "*"):
                quotas[pk] = 0
            else:
                q_num = safe_int(q_in, -1)
                if q_num > 0:
                    quotas[pk] = q_num
                elif q_num == 0:
                    continue
                else:
                    quotas[pk] = 0
    else:
        quotas, plan_warnings, ask_each = parse_platform_quota_spec(raw_plan, unlocked_order)
        for w in plan_warnings:
            print(f"  {C.YELLOW}[!] {w}{C.RESET}")
        if ask_each and quotas and not unattended_cli:
            print(f"  {C.DIM}(Nhập số nhiệm vụ cho nền tảng đã chọn: Enter = không giới hạn, 0 = bỏ qua){C.RESET}")
            refined: Dict[str, int] = {}
            for pk in list(quotas.keys()):
                q_in = input(f"    - Chỉ tiêu {C.BOLD}{platform_display_name(pk)}{C.RESET} ({pk}): ").strip().lower()
                if q_in in ("", "inf", "unlimited", "*"):
                    refined[pk] = 0
                else:
                    q_num = safe_int(q_in, -1)
                    if q_num > 0:
                        refined[pk] = q_num
                    elif q_num == 0:
                        continue
                    else:
                        refined[pk] = 0
            quotas = refined

    if not quotas:
        return "Không có nền tảng nào có chỉ tiêu > 0 để chạy."

    plan_summary_str = format_quota_plan(quotas)
    print(f"  {C.GREEN}[✓] Kế hoạch chỉ tiêu đã chốt:{C.RESET} {C.BOLD}{plan_summary_str}{C.RESET}")
    print(f"  {C.DIM}Cấu hình: sort={sort_mode} | min_reward={fmt_money(min_reward)} | max_fails={max_consec_fail}{C.RESET}")

    if cfg is not None:
        if raw_plan and raw_plan.lower() != "setup":
            cfg["last_batch_plan"] = raw_plan
        else:
            cfg["last_batch_plan"] = ", ".join(f"{k}={v if v > 0 else '*'}" for k, v in quotas.items())
        save_config(cfg, config_path=config_path)

    print("─" * 84)
    if unattended_cli:
        round_robin_mode = (schedule_cli or "priority").lower() in ("round_robin", "rr", "2")
        only_api_check = True if api_only_cli is None else bool(api_only_cli)
        unattended_auto_skip = True
        auto_delay_sec = default_delay
        auto_open_browser = False
        max_orders = max(0, max_orders_cli or 0)
    else:
        if schedule_cli:
            round_robin_mode = schedule_cli.lower() in ("round_robin", "rr", "2")
        else:
            sched_in = input("Ưu tiên lấy đơn: [1] Thưởng cao nhất (mặc định)  |  [2] Xoay vòng đều các MXH: ").strip()
            round_robin_mode = sched_in == "2"

        if api_only_cli is not None:
            only_api_check = bool(api_only_cli)
        else:
            api_only_in = input("Chỉ nhận đơn tự động (API-Check hoặc Auto-Screenshot LinkedIn)? (Y/n, mặc định Y): ").strip().lower()
            only_api_check = api_only_in != "n"

        has_any_auto_in_scope = any(auto_status_map.get(pk, False) for pk in quotas)
        unattended_auto_skip = True
        auto_delay_sec = default_delay
        if has_any_auto_in_scope:
            unatt_in = input("Rảnh tay hoàn toàn: tự hủy & sang đơn tiếp nếu Auto không duyệt? (Y/n, mặc định Y): ").strip().lower()
            unattended_auto_skip = unatt_in != "n"
            if delay_cli is None:
                d_in = input(f"Độ trễ nghỉ giữa các lần Auto (giây, mặc định {default_delay}s, ±25%): ").strip()
                auto_delay_sec = max(0, safe_int(d_in, default_delay))

        has_manual_in_scope = any(not auto_status_map.get(pk, False) for pk in quotas) or not only_api_check
        auto_open_browser = False if unattended_cli else True
        if has_manual_in_scope or not unattended_auto_skip:
            open_in = input("Tự động mở trình duyệt cho đơn thủ công / cần ảnh? (Y/n, mặc định Y): ").strip().lower()
            auto_open_browser = open_in != "n"

        if max_orders_cli is not None:
            max_orders = max(0, max_orders_cli)
        else:
            global_limit_in = input("Giới hạn TỔNG số đơn toàn phiên (Enter = chạy đến khi đủ chỉ tiêu): ").strip()
            max_orders = max(0, safe_int(global_limit_in, 0))

    initial_rows = ((fresh_meta.get("list") or {}).get("rows")) or data.get("tasks") or []
    candidate_pool: List[Dict[str, Any]] = []
    for r in initial_rows:
        if not isinstance(r, dict):
            continue
        rplat = canonical_platform(safe_str(r.get("platform"), ""))
        ract = safe_str(r.get("action"), "")
        if rplat not in quotas:
            continue
        candidate_pool.append({
            "id": safe_str(r.get("id"), ""),
            "platform": rplat,
            "action": ract,
            "label": safe_str(r.get("label"), f"{ract} on {rplat}"),
            "target": safe_str(r.get("target"), ""),
            "reward": safe_float(r.get("reward")),
            "left": safe_int(r.get("left")),
            "level": r.get("level"),
            "locked": bool(r.get("locked")),
            "api_check": bool(site_kinds.get(f"{rplat}:{ract.lower()}")) or bool(r.get("api_check")),
        })

    tried_ids: Set[str] = set()
    plat_stats: Dict[str, Dict[str, Any]] = {
        pk: {
            "completed": 0,
            "approved": 0,
            "queued": 0,
            "submitted": 0,
            "skipped": 0,
            "auto_ok": 0,
            "consec_auto_fail": 0,
            "earned_usd": 0.0,
            "pending_usd": 0.0,
        }
        for pk in quotas
    }
    paused_plats: Set[str] = set()
    pause_reasons: Dict[str, str] = {}
    skip_reasons: Dict[str, int] = {}
    cooldown_until: Dict[str, float] = {}  # platform -> epoch seconds (hourly limit / server wait)
    rr_keys = list(quotas.keys())
    rr_cursor = 0
    blocked_ids: Set[str] = set()  # task bị bỏ qua cố ý (vd IG không hỗ trợ auto) - không clear khi retry
    current_open_tid: Optional[str] = None
    order_index = 0
    session_start_ts = time.time()

    def _bump_skip_reason(reason: str) -> None:
        key = truncate_plain(reason or "Khác", 36)
        skip_reasons[key] = skip_reasons.get(key, 0) + 1

    def _skip_non_auto_instagram(tid: str, act: str, target_url: str, auto_attempted: bool) -> None:
        """Hủy task IG không có auto; không bao giờ mở nhánh làm thủ công cho Instagram."""
        nonlocal current_open_tid
        blocked_ids.add(tid)
        tried_ids.add(tid)
        client.task_cancel(tid)
        current_open_tid = None
        plat_stats["instagram"]["skipped"] += 1
        reason = f"Instagram {act or 'task'} không hỗ trợ auto / cần thao tác tay (đã tắt IG thủ công)"
        _bump_skip_reason(reason)
        if logger:
            logger.log_event(
                tid, "instagram", act, "skipped",
                auto_used=auto_attempted, target=target_url,
                detail="Không có auto IG cho task này; đã tắt IG thủ công",
            )
        print(
            f"  {C.YELLOW}[Skip IG #{tid}]{C.RESET} Task Instagram ({act or 'unknown'}) "
            f"không chạy auto được và cơ chế IG thủ công đã tắt -> hủy đơn, tìm nhiệm vụ khác...\n"
        )

    def get_active_platforms() -> Set[str]:
        active: Set[str] = set()
        now_ts = time.time()
        expired = [pk for pk, ts in cooldown_until.items() if ts <= now_ts]
        for pk in expired:
            cooldown_until.pop(pk, None)
        for pk, limit in quotas.items():
            if pk in paused_plats:
                continue
            if limit > 0 and plat_stats[pk]["completed"] >= limit:
                continue
            if float(cooldown_until.get(pk, 0.0)) > now_ts:
                continue
            active.add(pk)
        return active

    auto_shot_plats: Set[str] = (
        {"linkedin"}
        if (auto_status_map.get("linkedin") and USING_CAMOUFOX and li_auto_shot)
        else set()
    )

    print(
        f"\n{C.GREEN}[*] Bắt đầu vòng lặp chạy nhiệm vụ!{C.RESET} "
        f"(Nhấn {C.BOLD}Ctrl+C{C.RESET} bất cứ lúc nào để dừng an toàn)\n"
    )

    try:
        while True:
            total_completed = sum(v["completed"] for v in plat_stats.values())
            if max_orders > 0 and total_completed >= max_orders:
                print(f"\n{C.GREEN}[+] Đã đạt giới hạn tổng {max_orders} đơn đặt trước.{C.RESET}")
                break

            active_plats = get_active_platforms()
            if not active_plats:
                now_ts = time.time()
                pending_cooldowns = [
                    (pk, ts)
                    for pk, ts in cooldown_until.items()
                    if ts > now_ts and (quotas.get(pk, 0) <= 0 or plat_stats[pk]["completed"] < quotas.get(pk, 0))
                    and pk not in paused_plats
                ]
                if pending_cooldowns:
                    next_plat, next_ts = min(pending_cooldowns, key=lambda x: x[1])
                    wait_sec = max(3, int(next_ts - now_ts))
                    pending = ", ".join(
                        f"{platform_short_name(pk)}[{plat_stats[pk]['completed']}/{quotas[pk]}]"
                        for pk, _ in sorted(pending_cooldowns)
                    )
                    print(
                        f"\n{C.YELLOW}[!] Tất cả nền tảng còn thiếu chỉ tiêu đang bị giới hạn giờ ({pending}).{C.RESET} "                        f"{C.DIM}Sẽ tiếp tục sau {fmt_duration(wait_sec)} khi tới hạn {platform_short_name(next_plat)}... (Ctrl+C để dừng){C.RESET}"
                    )
                    countdown_wait(wait_sec, message=f"Chờ {fmt_duration(wait_sec)} theo giới hạn giờ của web")
                    continue
                print(f"\n{C.BOLD}{C.GREEN}[✓] ĐÃ KẾT THÚC TOÀN BỘ CHỈ TIÊU KHẢ DỤNG!{C.RESET}")
                break

            preferred_plat = ""
            if round_robin_mode and rr_keys:
                for _ in range(len(rr_keys)):
                    cand_rr = rr_keys[rr_cursor % len(rr_keys)]
                    rr_cursor += 1
                    if cand_rr in active_plats:
                        preferred_plat = cand_rr
                        break

            task_obj: Optional[Dict[str, Any]] = None
            acc_obj: Optional[Dict[str, Any]] = None
            start_res: Optional[Dict[str, Any]] = None

            if act_state == "continue" and active_task:
                act_state = "cleared"
                tid_act = safe_str(active_task.get("order_id") or active_task.get("id"), "")
                plat_act = canonical_platform(safe_str(active_task.get("platform"), ""))
                if plat_act in active_plats:
                    acc_obj = find_social_account(socials, plat_act)
                    if tid_act and acc_obj and acc_obj.get("id"):
                        tried_ids.add(tid_act)
                        start_res = client.task_start(tid_act, int(acc_obj["id"]))
                        if start_res.get("ok"):
                            task_obj = {
                                "id": tid_act,
                                "platform": plat_act,
                                "action": safe_str(active_task.get("action"), ""),
                                "label": safe_str(active_task.get("label"), f"Task #{tid_act}"),
                                "target": safe_str(active_task.get("target_url") or active_task.get("target"), ""),
                                "reward": safe_float(active_task.get("reward")),
                                "api_check": bool(start_res.get("api_check_enabled")),
                            }

            if not task_obj or not start_res or not acc_obj:
                elapsed = max(1.0, time.time() - session_start_ts)
                tot_earned_live = sum(v["earned_usd"] for v in plat_stats.values())
                rate_hr = tot_earned_live / (elapsed / 3600.0)
                progress_bar = format_live_quota_bar(quotas, plat_stats, paused_plats)
                print(
                    f"{C.CYAN}[*] Tìm đơn...{C.RESET} | {progress_bar} | "
                    f"{C.DIM}{fmt_duration(elapsed)} (~{fmt_money(rate_hr)}/giờ){C.RESET}"
                )
                task_obj, acc_obj, start_res, candidate_pool = claim_next_valid_task(
                    client,
                    socials=socials,
                    site_kinds=site_kinds,
                    candidate_pool=candidate_pool,
                    tried_ids=tried_ids,
                    allowed_platforms=active_plats,
                    preferred_platform=preferred_plat,
                    only_api_check=only_api_check,
                    max_pages_fetch=12,
                    min_reward=min_reward,
                    sort_mode=sort_mode,
                    skip_leveled=skip_leveled,
                    auto_screenshot_platforms=auto_shot_plats,
                    blocked_ids=blocked_ids,
                )
                if start_res and start_res.get("auth_expired"):
                    print(f"\n{C.RED}[DỪNG KHẨN]{C.RESET} Cookie PR.SOCIAL hết hạn! Hãy cập nhật lại ở mục [K].")
                    ring_bell(sound_on)
                    break

            if not task_obj or not start_res or not acc_obj:
                active_plats_now = get_active_platforms()
                if not active_plats_now:
                    # Có thể tất cả nền tảng còn thiếu chỉ tiêu đang bị cooldown giới hạn giờ.
                    now_ts = time.time()
                    pending_cooldowns = [
                        (pk, ts)
                        for pk, ts in cooldown_until.items()
                        if ts > now_ts and (quotas.get(pk, 0) <= 0 or plat_stats[pk]["completed"] < quotas.get(pk, 0))
                        and pk not in paused_plats
                    ]
                    if pending_cooldowns:
                        next_plat, next_ts = min(pending_cooldowns, key=lambda x: x[1])
                        wait_sec = max(3, int(next_ts - now_ts))
                        pending = ", ".join(
                            f"{platform_short_name(pk)}[{plat_stats[pk]['completed']}/{quotas[pk]}]"
                            for pk, _ in sorted(pending_cooldowns)
                        )
                        print(
                            f"\n{C.YELLOW}[!] Tạm dừng các nền tảng còn thiếu chỉ tiêu do giới hạn giờ ({pending}).{C.RESET} "
                            f"{C.DIM}Sẽ tiếp tục sau {fmt_duration(wait_sec)} khi tới hạn {platform_short_name(next_plat)}... (Ctrl+C để dừng){C.RESET}"
                        )
                        countdown_wait(wait_sec, message=f"Chờ {fmt_duration(wait_sec)} theo giới hạn giờ của web")
                        continue
                    break
                _wait_for_more_tasks(
                    client=client,
                    quotas=quotas,
                    plat_stats=plat_stats,
                    active_plats=active_plats_now,
                    preferred_plat=preferred_plat,
                    sort_mode=sort_mode,
                    candidate_pool=candidate_pool,
                    tried_ids=tried_ids,
                    blocked_ids=blocked_ids,
                    cooldown_until=cooldown_until,
                )
                continue

            order_index += 1
            tid = safe_str(task_obj["id"])
            current_open_tid = tid
            plat = canonical_platform(safe_str(task_obj["platform"]))
            act = safe_str(task_obj["action"]).lower()
            reward_usd = safe_float(task_obj["reward"])
            supports_api = bool(task_obj.get("api_check")) or bool(start_res.get("api_check_enabled"))

            info = resolve_start_payload(client, start_res, fallback_target=safe_str(task_obj.get("target"), ""))
            target_url = info["target_url"] or safe_str(task_obj.get("target"), "")
            target_username = info["target_username"] or safe_str(task_obj.get("target"), "")
            assigned_comment = info["assigned_comment"]
            wait_sec = max(cooldown_sec, info["submit_after_sec"])
            max_try = min(4, max(2, info["attempts_max"] or attempts_max))

            p_lim = quotas.get(plat, 0)
            p_cur = plat_stats[plat]["completed"] + 1
            quota_tag = f"{p_cur}/{p_lim}" if p_lim > 0 else f"{p_cur}/∞"

            print("═" * 84)
            print(
                f"{C.BOLD}{C.GREEN}ĐƠN #{order_index}{C.RESET} | "
                f"{C.BOLD}{platform_display_name(plat)} ({quota_tag}){C.RESET} | "
                f"Task {C.BOLD}#{tid}{C.RESET} | Thưởng: {C.BOLD}{C.GREEN}{fmt_money(reward_usd)}{C.RESET}"
            )
            print(f"• Hành động : {C.CYAN}{plat}:{act}{C.RESET}  |  Tài khoản làm: {C.BOLD}@{acc_obj.get('username')}{C.RESET}")
            print(f"• Link      : {C.CYAN}{target_url}{C.RESET}")
            if assigned_comment:
                print(f"• Bình luận : {C.YELLOW}{assigned_comment}{C.RESET}")

            # ----------------------------------------------------------------
            # NHÁNH TỰ ĐỘNG HÓA INSTAGRAM / X / GITHUB / TIKTOK / LINKEDIN
            # ----------------------------------------------------------------
            auto_attempted = False
            auto_done = False
            auto_meta: Dict[str, Any] = {}
            auto_err_msg = ""

            if plat == "instagram" and act == "follow" and auto_status_map.get("instagram"):
                auto_attempted = True
                ok_ig, ig_msg = try_auto_instagram_follow(ig_client, target_url, fallback_target=target_username, out_meta=auto_meta)
                if ok_ig:
                    auto_done = True
                    plat_stats[plat]["auto_ok"] += 1
                    plat_stats[plat]["consec_auto_fail"] = 0
                    print(f"  {C.GREEN}[✓] {ig_msg}{C.RESET}")
                else:
                    auto_err_msg = ig_msg
                    plat_stats[plat]["consec_auto_fail"] += 1
                    print(f"  {C.YELLOW}[!] Auto-Follow IG thất bại: {ig_msg}{C.RESET}")

            elif plat == "twitter" and act == "follow" and auto_status_map.get("twitter"):
                auto_attempted = True
                ok_x, x_msg = try_auto_x_follow(x_client, target_url, fallback_target=target_username, out_meta=auto_meta)
                if ok_x:
                    auto_done = True
                    plat_stats[plat]["auto_ok"] += 1
                    plat_stats[plat]["consec_auto_fail"] = 0
                    print(f"  {C.GREEN}[✓] {x_msg}{C.RESET}")
                else:
                    auto_err_msg = x_msg
                    plat_stats[plat]["consec_auto_fail"] += 1
                    print(f"  {C.YELLOW}[!] Auto-Follow X thất bại: {x_msg}{C.RESET}")

            elif plat == "github" and act in ("follow", "star", "fork", "") and auto_status_map.get("github"):
                auto_attempted = True
                ok_gh, gh_msg = try_auto_github_action(gh_client, act, target_url, fallback_target=target_username, out_meta=auto_meta)
                if ok_gh:
                    auto_done = True
                    plat_stats[plat]["auto_ok"] += 1
                    plat_stats[plat]["consec_auto_fail"] = 0
                    print(f"  {C.GREEN}[✓] {gh_msg}{C.RESET}")
                else:
                    auto_err_msg = gh_msg
                    plat_stats[plat]["consec_auto_fail"] += 1
                    print(f"  {C.YELLOW}[!] Auto GitHub thất bại: {gh_msg}{C.RESET}")

            elif plat == "tiktok" and act in ("follow", "like", "digg", "") and auto_status_map.get("tiktok"):
                auto_attempted = True
                ok_tt, tt_msg = try_auto_tiktok_action(tt_client, act, target_url, fallback_target=target_username, out_meta=auto_meta)
                if ok_tt:
                    auto_done = True
                    plat_stats[plat]["auto_ok"] += 1
                    plat_stats[plat]["consec_auto_fail"] = 0
                    print(f"  {C.GREEN}[✓] {tt_msg}{C.RESET}")
                else:
                    auto_err_msg = tt_msg
                    plat_stats[plat]["consec_auto_fail"] += 1
                    print(f"  {C.YELLOW}[!] Auto TikTok thất bại: {tt_msg}{C.RESET}")

            elif plat == "linkedin" and act in ("follow", "") and auto_status_map.get("linkedin"):
                auto_attempted = True
                ok_li, li_msg = try_auto_linkedin_action(
                    li_client,
                    act,
                    target_url,
                    fallback_target=target_username,
                    task_id=tid,
                    take_screenshot=li_auto_shot,
                    out_meta=auto_meta,
                )
                if ok_li:
                    auto_done = True
                    plat_stats[plat]["auto_ok"] += 1
                    plat_stats[plat]["consec_auto_fail"] = 0
                    print(f"  {C.GREEN}[✓] {li_msg}{C.RESET}")
                else:
                    auto_err_msg = li_msg
                    plat_stats[plat]["consec_auto_fail"] += 1
                    print(f"  {C.YELLOW}[!] Auto LinkedIn thất bại: {li_msg}{C.RESET}")

            # Smart Circuit Breaker
            if auto_attempted and not auto_done:
                if auto_meta.get("auth_expired"):
                    paused_plats.add(plat)
                    pause_reasons[plat] = "Cookie hết hạn / checkpoint"
                    print(f"  {C.RED}[CIRCUIT BREAKER]{C.RESET} {platform_display_name(plat)} hết hạn Cookie/Checkpoint -> Tạm dừng NGAY!")
                    ring_bell(sound_on)
                elif auto_meta.get("captcha") and (
                    (plat == "tiktok" and tt_client and tt_client.headless)
                    or (plat == "linkedin" and li_client and li_client.headless)
                ):
                    paused_plats.add(plat)
                    pause_reasons[plat] = "Dính Captcha (headless)"
                    print(f"  {C.RED}[CIRCUIT BREAKER]{C.RESET} {platform_display_name(plat)} dính Captcha ở chế độ ngầm -> Tạm dừng riêng nền tảng này!")
                    ring_bell(sound_on)
                elif auto_meta.get("rate_limited"):
                    paused_plats.add(plat)
                    pause_reasons[plat] = "Giới hạn tốc độ (429 / rate limit)"
                    print(f"  {C.RED}[CIRCUIT BREAKER]{C.RESET} {platform_display_name(plat)} bị giới hạn tốc độ -> Tạm dừng bảo vệ tài khoản!")
                    ring_bell(sound_on)
                elif plat_stats[plat]["consec_auto_fail"] >= max_consec_fail:
                    paused_plats.add(plat)
                    pause_reasons[plat] = f"Lỗi liên tiếp {max_consec_fail} lần"
                    print(
                        f"  {C.RED}[CIRCUIT BREAKER]{C.RESET} {platform_display_name(plat)} lỗi {max_consec_fail} lần liên tiếp "
                        f"-> Tạm dừng riêng nền tảng này!"
                    )
                    ring_bell(sound_on)

            if auto_done and supports_api:
                countdown_wait(wait_sec, message=f"Chờ {wait_sec}s để PR.SOCIAL đồng bộ trước khi api-check")
                chk = poll_api_check_with_retries(client, tid, attempts_max=max_try, retry_interval=3)
                outcome = chk["outcome"]

                if outcome == "auth_expired":
                    print(f"\n{C.RED}[DỪNG KHẨN]{C.RESET} Cookie PR.SOCIAL hết hạn khi gọi api-check!")
                    ring_bell(sound_on)
                    break

                if outcome == "approved":
                    current_open_tid = None
                    plat_stats[plat]["completed"] += 1
                    plat_stats[plat]["approved"] += 1
                    rw_val = chk.get("reward")
                    earned_add = (safe_float(rw_val) / 10000.0) if rw_val is not None else reward_usd
                    plat_stats[plat]["earned_usd"] += earned_add
                    bal_str = fmt_units_to_usd(chk.get("balance")) if chk.get("balance") is not None else "-"
                    done_now = plat_stats[plat]["completed"]
                    done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                    print(
                        f"  {C.BOLD}{C.GREEN}[HOÀN THÀNH TỰ ĐỘNG #{tid}]{C.RESET} +{fmt_money(earned_add)} "
                        f"(Số dư: {bal_str}){C.YELLOW}{done_badge}{C.RESET}\n"
                    )
                    if logger:
                        logger.log_event(tid, plat, act, "approved", reward_usd=earned_add, auto_used=True, target=target_url, detail=f"Auto duyệt (Số dư: {bal_str})")
                    if get_active_platforms() and auto_delay_sec > 0:
                        actual_wait = jitter_delay(auto_delay_sec)
                        countdown_wait(actual_wait, message=f"Nghỉ chống spam MXH ({actual_wait}s)")
                    continue

                if outcome == "queued":
                    current_open_tid = None
                    plat_stats[plat]["completed"] += 1
                    plat_stats[plat]["queued"] += 1
                    plat_stats[plat]["pending_usd"] += reward_usd
                    w_min = chk.get("wait_min", 0)
                    done_now = plat_stats[plat]["completed"]
                    done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                    print(
                        f"  {C.CYAN}[ĐÃ VÀO HÀNG ĐỢI #{tid}]{C.RESET} Xác minh nền (~{w_min}p, chờ duyệt +{fmt_money(reward_usd)})"
                        f"{C.YELLOW}{done_badge}{C.RESET}\n"
                    )
                    if logger:
                        logger.log_event(tid, plat, act, "queued", pending_usd=reward_usd, auto_used=True, target=target_url, detail=f"Hàng đợi ~{w_min}p")
                    if get_active_platforms() and auto_delay_sec > 0:
                        actual_wait = jitter_delay(auto_delay_sec)
                        countdown_wait(actual_wait, message=f"Nghỉ chống spam MXH ({actual_wait}s)")
                    continue

                if unattended_auto_skip:
                    client.task_cancel(tid)
                    current_open_tid = None
                    plat_stats[plat]["skipped"] += 1
                    _bump_skip_reason("PR.SOCIAL chưa xác nhận sau Auto")
                    if logger:
                        logger.log_event(tid, plat, act, "auto_skip", auto_used=True, target=target_url, detail="api-check chưa xác nhận")
                    print(f"  {C.YELLOW}[Auto-Skip #{tid}]{C.RESET} PR.SOCIAL chưa xác nhận -> Đã hủy & sang đơn tiếp...\n")
                    continue

                print(f"  {C.YELLOW}[!] api-check chưa duyệt ngay sau Auto. Chuyển sang điều khiển tay.{C.RESET}")

            elif auto_attempted and not auto_done and unattended_auto_skip:
                client.task_cancel(tid)
                current_open_tid = None
                plat_stats[plat]["skipped"] += 1
                _bump_skip_reason(auto_err_msg or "Auto lỗi")
                if logger:
                    logger.log_event(tid, plat, act, "error", auto_used=True, target=target_url, detail=auto_err_msg)
                print(f"  {C.YELLOW}[Auto-Skip #{tid}]{C.RESET} Đã hủy đơn lỗi & sang đơn tiếp...\n")
                continue

            elif auto_done and not supports_api:
                shot_path_auto = safe_str(auto_meta.get("screenshot_path"), "")
                if plat == "linkedin" and li_auto_shot and shot_path_auto and Path(shot_path_auto).exists():
                    countdown_wait(wait_sec, message=f"Chờ {wait_sec}s trước khi nộp ảnh minh chứng LinkedIn")
                    sub = client.task_submit_screenshot(tid, shot_path_auto)
                    if sub.get("ok") or sub.get("status_code") == 200:
                        current_open_tid = None
                        plat_stats[plat]["completed"] += 1
                        plat_stats[plat]["submitted"] += 1
                        plat_stats[plat]["pending_usd"] += reward_usd
                        done_now = plat_stats[plat]["completed"]
                        done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                        print(
                            f"  {C.GREEN}[ĐÃ NỘP ẢNH TỰ ĐỘNG #{tid}]{C.RESET} Trạng thái: pending_review "
                            f"(Chờ duyệt +{fmt_money(reward_usd)}){C.YELLOW}{done_badge}{C.RESET}\n"
                        )
                        if logger:
                            logger.log_event(
                                tid, plat, act, "submitted",
                                pending_usd=reward_usd, auto_used=True,
                                target=target_url, detail="Auto-LI + Nộp ảnh (pending_review)",
                            )
                        if not li_keep_shot:
                            try:
                                Path(shot_path_auto).unlink(missing_ok=True)
                            except Exception:
                                pass
                        if get_active_platforms() and auto_delay_sec > 0:
                            actual_wait = jitter_delay(auto_delay_sec)
                            countdown_wait(actual_wait, message=f"Nghỉ chống spam MXH ({actual_wait}s)")
                        continue

                    err_sub = safe_str(sub.get("message") or sub.get("error"), f"HTTP {sub.get('status_code')}")
                    print(f"  {C.YELLOW}[!] Nộp ảnh tự động #{tid} thất bại: {err_sub}{C.RESET}")
                    if unattended_auto_skip:
                        client.task_cancel(tid)
                        current_open_tid = None
                        plat_stats[plat]["skipped"] += 1
                        _bump_skip_reason(f"Lỗi nộp ảnh: {err_sub}")
                        if logger:
                            logger.log_event(tid, plat, act, "error", auto_used=True, target=target_url, detail=f"Lỗi nộp ảnh: {err_sub}")
                        continue

                if unattended_cli:
                    client.task_cancel(tid)
                    current_open_tid = None
                    plat_stats[plat]["skipped"] += 1
                    _bump_skip_reason("Cần nộp ảnh (unattended)")
                    if logger:
                        logger.log_event(tid, plat, act, "auto_skip", auto_used=True, target=target_url, detail="Yêu cầu ảnh chụp")
                    continue
                print(f"  {C.CYAN}[i] Thao tác {plat}:{act} đã xong tự động, PR.SOCIAL yêu cầu nộp ảnh chụp màn hình.{C.RESET}")

            if unattended_cli:
                client.task_cancel(tid)
                current_open_tid = None
                plat_stats[plat]["skipped"] += 1
                _bump_skip_reason("Bỏ qua đơn thủ công (unattended)")
                continue

            # Không làm Instagram thủ công: chỉ chạy IG auto (follow), task khác hủy để quét tiếp.
            if plat == "instagram":
                _skip_non_auto_instagram(tid, act, target_url, auto_attempted)
                continue

            # ----------------------------------------------------------------
            # NHÁNH THỦ CÔNG / FALLBACK (MỞ TRÌNH DUYỆT & CHỜ XÁC NHẬN)
            # ----------------------------------------------------------------
            print(
                "• Xác minh  : "
                + (f"{C.GREEN}API-CHECK tự động{C.RESET}" if supports_api else f"{C.YELLOW}Nộp ảnh chụp màn hình{C.RESET}")
            )

            if (not auto_done) or (auto_done and not supports_api):
                if auto_open_browser and target_url.startswith("http"):
                    try:
                        webbrowser.open(target_url)
                    except Exception:
                        pass
                if not auto_done:
                    countdown_wait(wait_sec, message=f"Chờ cooldown {wait_sec}s để bạn thao tác trên {plat}")

            order_finished = False
            stop_requested = False

            while not order_finished and not stop_requested:
                if supports_api:
                    prompt_txt = (
                        f"  {C.BOLD}>> Đã thao tác xong trên {plat}?{C.RESET} "
                        f"[{C.GREEN}Enter{C.RESET}] Check & nhận đơn kế  |  "
                        f"[{C.YELLOW}s{C.RESET}] Bỏ qua  |  "
                        f"[{C.RED}q{C.RESET}] Dừng hẳn: "
                    )
                else:
                    prompt_txt = (
                        f"  {C.BOLD}>> Nhiệm vụ cần ảnh:{C.RESET} "
                        f"Dán đường dẫn ảnh để gửi  |  "
                        f"[{C.YELLOW}s{C.RESET}] Bỏ qua  |  "
                        f"[{C.RED}q{C.RESET}] Dừng hẳn: "
                    )

                ans = input(prompt_txt).strip()
                low_ans = ans.lower()

                if low_ans in ("q", "quit", "exit", "stop", "0"):
                    stop_requested = True
                    break

                if low_ans in ("s", "skip", "cancel"):
                    client.task_cancel(tid)
                    current_open_tid = None
                    plat_stats[plat]["skipped"] += 1
                    _bump_skip_reason("Người dùng bỏ qua")
                    if logger:
                        logger.log_event(tid, plat, act, "skipped", target=target_url, detail="Bỏ qua thủ công")
                    print(f"  {C.YELLOW}[Đã hủy #{tid}]{C.RESET} -> Tự động nhận đơn mới...\n")
                    order_finished = True
                    break

                if supports_api:
                    chk = poll_api_check_with_retries(client, tid, attempts_max=max_try, retry_interval=3)
                    outcome = chk["outcome"]

                    if outcome == "auth_expired":
                        print(f"\n{C.RED}[DỪNG KHẨN]{C.RESET} Cookie PR.SOCIAL hết hạn!")
                        stop_requested = True
                        break

                    if outcome == "approved":
                        current_open_tid = None
                        plat_stats[plat]["completed"] += 1
                        plat_stats[plat]["approved"] += 1
                        rw_val = chk.get("reward")
                        earned_add = (safe_float(rw_val) / 10000.0) if rw_val is not None else reward_usd
                        plat_stats[plat]["earned_usd"] += earned_add
                        bal_str = fmt_units_to_usd(chk.get("balance")) if chk.get("balance") is not None else "-"
                        done_now = plat_stats[plat]["completed"]
                        done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                        print(
                            f"  {C.BOLD}{C.GREEN}[HOÀN THÀNH #{tid}]{C.RESET} +{fmt_money(earned_add)} "
                            f"(Số dư: {bal_str}){C.YELLOW}{done_badge}{C.RESET}\n"
                        )
                        if logger:
                            logger.log_event(tid, plat, act, "approved", reward_usd=earned_add, target=target_url, detail=f"Duyệt tay (Số dư: {bal_str})")
                        order_finished = True
                        break

                    if outcome == "queued":
                        current_open_tid = None
                        plat_stats[plat]["completed"] += 1
                        plat_stats[plat]["queued"] += 1
                        plat_stats[plat]["pending_usd"] += reward_usd
                        w_min = chk.get("wait_min", 0)
                        done_now = plat_stats[plat]["completed"]
                        done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                        print(
                            f"  {C.CYAN}[ĐÃ VÀO HÀNG ĐỢI #{tid}]{C.RESET} Xác minh nền (~{w_min}p){C.YELLOW}{done_badge}{C.RESET}\n"
                        )
                        if logger:
                            logger.log_event(tid, plat, act, "queued", pending_usd=reward_usd, target=target_url, detail=f"Hàng đợi ~{w_min}p")
                        order_finished = True
                        break

                    err_detail = safe_str((chk.get("raw") or {}).get("error"), "Hệ thống chưa ghi nhận thao tác trên MXH")
                    print(f"  {C.RED}[Chưa duyệt #{tid}]{C.RESET} {err_detail}.")
                    retry_cmd = input(
                        f"     [{C.GREEN}Enter{C.RESET}] Thử check lại  |  "
                        f"[{C.YELLOW}s{C.RESET}] Hủy & lấy đơn mới  |  "
                        f"[{C.RED}q{C.RESET}] Dừng hẳn: "
                    ).strip().lower()
                    if retry_cmd in ("q", "quit", "stop", "0"):
                        stop_requested = True
                        break
                    if retry_cmd in ("s", "skip", "cancel"):
                        client.task_cancel(tid)
                        current_open_tid = None
                        plat_stats[plat]["skipped"] += 1
                        _bump_skip_reason(err_detail)
                        if logger:
                            logger.log_event(tid, plat, act, "skipped", target=target_url, detail=err_detail)
                        print(f"  {C.YELLOW}[Đã bỏ qua #{tid}]{C.RESET} -> Tự động nhận đơn mới...\n")
                        order_finished = True
                        break
                else:
                    if not ans:
                        print(f"  {C.YELLOW}Vui lòng nhập đường dẫn file ảnh chụp màn hình (hoặc gõ 's' để bỏ qua).{C.RESET}")
                        continue
                    sub = client.task_submit_screenshot(tid, ans)
                    if sub.get("ok") or sub.get("status_code") == 200:
                        current_open_tid = None
                        plat_stats[plat]["completed"] += 1
                        plat_stats[plat]["submitted"] += 1
                        plat_stats[plat]["pending_usd"] += reward_usd
                        done_now = plat_stats[plat]["completed"]
                        done_badge = f" (ĐỦ CHỈ TIÊU {done_now}/{p_lim}!)" if (p_lim > 0 and done_now >= p_lim) else ""
                        print(f"  {C.GREEN}[ĐÃ GỬI ẢNH #{tid}]{C.RESET} Chờ duyệt (+{fmt_money(reward_usd)}){C.YELLOW}{done_badge}{C.RESET}\n")
                        if logger:
                            logger.log_event(tid, plat, act, "submitted", pending_usd=reward_usd, target=target_url, detail="Đã nộp ảnh")
                        order_finished = True
                        break
                    print(f"  {C.RED}[Lỗi gửi ảnh]{C.RESET} {json.dumps(sub, ensure_ascii=False)}")

            if stop_requested:
                print(f"\n{C.YELLOW}[!] Đã nhận lệnh dừng từ người dùng.{C.RESET}")
                break

    except KeyboardInterrupt:
        print(f"\n\n{C.YELLOW}[!] Đã dừng khẩn cấp bằng Ctrl+C.{C.RESET}")

    if current_open_tid:
        print(f"{C.DIM}-> Đang tự động hủy đơn chưa hoàn tất #{current_open_tid} để tránh kẹt tài khoản...{C.RESET}")
        client.task_cancel(current_open_tid)

    elapsed_total = max(1.0, time.time() - session_start_ts)
    print("\n" + "═" * 84)
    print(f"{C.BOLD}{C.GREEN}BÁO CÁO TỔNG KẾT PHIÊN (Thời gian: {fmt_duration(elapsed_total)}){C.RESET}")
    print("─" * 84)
    print(f"{C.BOLD}{'Nền tảng':<13} {'Hoàn thành':<11} {'AutoOK':<8} {'Duyệt/Đợi/Ảnh':<15} {'Bỏ':<5} {'Thực duyệt':<12} {'Chờ duyệt'}{C.RESET}")
    print("─" * 84)

    tot_done = tot_auto = tot_skip = 0
    tot_earn = tot_pend = 0.0
    for pk, limit in quotas.items():
        st = plat_stats[pk]
        done = st["completed"]
        tot_done += done
        tot_auto += st["auto_ok"]
        tot_skip += st["skipped"]
        tot_earn += st["earned_usd"]
        tot_pend += st["pending_usd"]
        target_str = f"{done}/{limit}" if limit > 0 else f"{done}/∞"
        tri = f"{st['approved']}/{st['queued']}/{st['submitted']}"
        pause_mark = f" {C.RED}[DỪNG]{C.RESET}" if pk in paused_plats else ""
        print(
            f"{C.BOLD}{platform_display_name(pk):<13}{C.RESET} "
            f"{C.CYAN}{target_str:<11}{C.RESET} "
            f"{st['auto_ok']:<8} "
            f"{tri:<15} "
            f"{st['skipped']:<5} "
            f"{C.GREEN}{fmt_money(st['earned_usd']):<12}{C.RESET} "
            f"{C.YELLOW}{fmt_money(st['pending_usd'])}{C.RESET}{pause_mark}"
        )

    if pause_reasons:
        print("─" * 84)
        print(f"{C.RED}Lý do Circuit Breaker tạm dừng:{C.RESET}")
        for pk, rsn in pause_reasons.items():
            print(f"  • {platform_display_name(pk)}: {rsn}")

    if skip_reasons:
        print("─" * 84)
        print(f"{C.YELLOW}Thống kê lý do bỏ qua:{C.RESET}")
        for rsn, cnt in sorted(skip_reasons.items(), key=lambda x: -x[1])[:6]:
            print(f"  • {rsn}: {cnt} lần")

    avg_sec = elapsed_total / tot_done if tot_done > 0 else 0.0
    rate_hr = tot_earn / (elapsed_total / 3600.0)
    print("─" * 84)
    summary = (
        f"Xong: {tot_done} đơn (Auto: {tot_auto}, Bỏ: {tot_skip}) | "
        f"Thực duyệt: +{fmt_money(tot_earn)} | Chờ duyệt: +{fmt_money(tot_pend)} | "
        f"TB: {avg_sec:.1f}s/đơn (~{fmt_money(rate_hr)}/giờ)"
    )
    print(f"{C.BOLD}{C.GREEN}{summary}{C.RESET}")
    if logger:
        print(f"{C.DIM}Nhật ký phiên đã lưu tại: {logger.path.name}{C.RESET}")
    print("═" * 84)
    ring_bell(sound_on)
    if not unattended_cli:
        input("Nhấn Enter để quay lại Dashboard...")
    return summary


# ============================================================================
# CHẾ ĐỘ [D]: LÀM 1 NHIỆM VỤ ĐƠN LẺ (HỖ TRỢ IG, X, GITHUB, TIKTOK & LINKEDIN)
# ============================================================================

def run_single_task_workflow(
    client: PRSocialWebClient,
    data: Dict[str, Any],
    task_id_input: str = "",
    ig_client: Optional[InstagramWebClient] = None,
    x_client: Optional[XWebClient] = None,
    gh_client: Optional[GitHubWebClient] = None,
    tt_client: Optional[TikTokWebClient] = None,
    li_client: Optional[LinkedInWebClient] = None,
    cfg: Optional[Dict[str, str]] = None,
    logger: Optional[SessionLogger] = None,
) -> str:
    if not client.cookie:
        return "Chưa cấu hình Web Cookie. Hãy nhấn [K] để nhập Cookie trước."

    fresh_meta = client.fetch_tasks_meta(page=1) or {}
    tasks = data.get("tasks") or []
    meta = data.get("task_meta") or {}
    site_kinds = fresh_meta.get("site_kinds") or meta.get("site_kinds") or {}
    cooldown_sec = safe_int(fresh_meta.get("cooldown_sec"), safe_int(meta.get("cooldown_sec"), 5))
    attempts_max = safe_int(fresh_meta.get("attempts_max"), safe_int(meta.get("attempts_max"), 3))
    active = fresh_meta.get("active") or meta.get("active")

    raw_accounts = fresh_meta.get("accounts") or []
    socials = data.get("socials") or []
    if raw_accounts:
        socials = [
            {
                "id": a.get("id"),
                "platform": canonical_platform(safe_str(a.get("platform"), "")),
                "username": safe_str(a.get("username"), ""),
                "state": safe_str(a.get("state"), "ok"),
            }
            for a in raw_accounts
            if isinstance(a, dict)
        ]

    print("\n" + "─" * 76)
    print(f"{C.BOLD}THỰC HIỆN 1 NHIỆM VỤ WEB CABINET{C.RESET}")

    act_state = handle_existing_active_task(client, active)
    if act_state == "abort":
        return "Đã quay lại Dashboard."

    tid = task_id_input.strip().lstrip("#")
    if act_state == "continue" and active:
        tid = safe_str(active.get("order_id") or active.get("id"), "")
    elif not tid:
        tid = input("Nhập ID nhiệm vụ cụ thể (Enter để tự nhận nhiệm vụ khả dụng tốt nhất): ").strip().lstrip("#")

    task_obj: Optional[Dict[str, Any]] = None
    acc: Optional[Dict[str, Any]] = None
    start_res: Optional[Dict[str, Any]] = None

    if tid:
        found_t = next((t for t in tasks if str(t.get("id")) == tid), None)
        platform = canonical_platform(safe_str((found_t or active or {}).get("platform"), ""))
        action = safe_str((found_t or active or {}).get("action"), "").lower()
        label = safe_str((found_t or active or {}).get("label"), f"Task #{tid}")
        target = safe_str((found_t or active or {}).get("target_url") or (found_t or active or {}).get("target"), "")
        reward_usd = safe_float((found_t or active or {}).get("reward"))

        if not platform:
            platform = canonical_platform(input("Nhập nền tảng MXH (VD: linkedin, tiktok, github, instagram, x...): "))

        acc = find_social_account(socials, platform)
        if not acc or not acc.get("id"):
            return f"Chưa liên kết tài khoản {platform_display_name(platform)} hợp lệ trên PR.SOCIAL."
        if acc.get("state") != "ok":
            return f"Tài khoản {platform} (@{acc.get('username')}) đang ở trạng thái '{acc.get('state')}', chưa thể làm nhiệm vụ."

        start_res = client.task_start(tid, int(acc["id"]))
        if not start_res.get("ok"):
            err_msg = safe_str(start_res.get("error") or start_res.get("message"), "Lỗi không xác định")
            print(f"{C.YELLOW}[!] Không thể nhận nhiệm vụ #{tid}: {err_msg}{C.RESET}")
            fb = input("Bạn có muốn tự động nhận 1 nhiệm vụ hợp lệ khác thay thế không? (Y/n): ").strip().lower()
            if fb == "n":
                return f"Không thể nhận nhiệm vụ #{tid}: {err_msg}"
            tid = ""
        else:
            task_obj = {
                "id": tid,
                "platform": platform,
                "action": action,
                "label": label,
                "target": target,
                "reward": reward_usd,
                "api_check": bool(site_kinds.get(f"{platform}:{action}")) or bool(start_res.get("api_check_enabled")),
            }

    if not tid or not task_obj or not start_res or not acc:
        print(f"{C.CYAN}[*] Đang tự động tìm và nhận nhiệm vụ khả dụng...{C.RESET}")
        tried: Set[str] = set()
        task_obj, acc, start_res, _ = claim_next_valid_task(
            client,
            socials=socials,
            site_kinds=site_kinds,
            candidate_pool=tasks,
            tried_ids=tried,
            allowed_platforms=None,
            only_api_check=False,
            max_pages_fetch=5,
        )
        if not task_obj or not start_res or not acc:
            return "Không tìm thấy nhiệm vụ khả dụng nào phù hợp với các tài khoản MXH hiện tại."
        tid = safe_str(task_obj["id"])

    platform = canonical_platform(safe_str(task_obj.get("platform"), ""))
    action = safe_str(task_obj.get("action"), "").lower()
    label = safe_str(task_obj.get("label"), f"Task #{tid}")
    target = safe_str(task_obj.get("target"), "")
    reward_usd = safe_float(task_obj.get("reward"))

    info = resolve_start_payload(client, start_res, fallback_target=target)
    comp_id = info["completion_id"]
    target_url = info["target_url"] or target
    target_username = info["target_username"] or target
    assigned_comment = info["assigned_comment"]
    wait_sec = max(cooldown_sec, info["submit_after_sec"])
    max_try = info["attempts_max"] or attempts_max
    supports_api_check = bool(task_obj.get("api_check")) or bool(site_kinds.get(f"{platform}:{action}")) or bool(start_res.get("api_check_enabled"))

    print(f"\n{C.GREEN}[+] Đã nhận nhiệm vụ #{tid} (Completion #{comp_id}){C.RESET}")
    print(f"• Nhiệm vụ  : {label} | Thưởng: {C.GREEN}{fmt_money(reward_usd)}{C.RESET}")
    print(f"• Tài khoản : @{acc.get('username')} (ID: {acc.get('id')})")
    if target_url:
        print(f"• Link      : {C.CYAN}{target_url}{C.RESET}")
    if assigned_comment:
        print(f"• Bình luận : {C.YELLOW}{assigned_comment}{C.RESET}")

    did_auto_social = False
    if platform == "instagram" and (not action or action == "follow") and ig_client and ig_client.is_configured:
        if input("Tự động Follow Instagram qua API ngay bây giờ? (Y/n, mặc định Y): ").strip().lower() != "n":
            ok_ig, ig_msg = try_auto_instagram_follow(ig_client, target_url, fallback_target=target_username)
            if ok_ig:
                did_auto_social = True
                print(f"  {C.GREEN}[✓] {ig_msg}{C.RESET}")
            else:
                print(f"  {C.YELLOW}[!] Không tự động Follow được: {ig_msg}{C.RESET}")
    elif platform == "twitter" and (not action or action == "follow") and x_client and x_client.is_configured:
        if input("Tự động Follow X/Twitter qua API ngay bây giờ? (Y/n, mặc định Y): ").strip().lower() != "n":
            ok_x, x_msg = try_auto_x_follow(x_client, target_url, fallback_target=target_username)
            if ok_x:
                did_auto_social = True
                print(f"  {C.GREEN}[✓] {x_msg}{C.RESET}")
            else:
                print(f"  {C.YELLOW}[!] Không tự động Follow X được: {x_msg}{C.RESET}")
    elif platform == "github" and (not action or action in ("follow", "star", "fork")) and gh_client and gh_client.is_configured:
        if input("Tự động thực hiện nhiệm vụ GitHub ngay bây giờ? (Y/n, mặc định Y): ").strip().lower() != "n":
            ok_gh, gh_msg = try_auto_github_action(gh_client, action, target_url, fallback_target=target_username)
            if ok_gh:
                did_auto_social = True
                print(f"  {C.GREEN}[✓] {gh_msg}{C.RESET}")
            else:
                print(f"  {C.YELLOW}[!] Không tự động thực hiện GitHub được: {gh_msg}{C.RESET}")
    elif platform == "tiktok" and (not action or action in ("follow", "like", "digg")) and tt_client and tt_client.is_configured:
        if input("Tự động thực hiện nhiệm vụ TikTok qua Camoufox ngay bây giờ? (Y/n, mặc định Y): ").strip().lower() != "n":
            ok_tt, tt_msg = try_auto_tiktok_action(tt_client, action, target_url, fallback_target=target_username)
            if ok_tt:
                did_auto_social = True
                print(f"  {C.GREEN}[✓] {tt_msg}{C.RESET}")
            else:
                print(f"  {C.YELLOW}[!] Không tự động thực hiện TikTok được: {tt_msg}{C.RESET}")
    elif platform == "linkedin" and (not action or action == "follow") and li_client and li_client.is_configured:
        li_auto_shot_s = parse_bool((cfg or {}).get("li_auto_screenshot", "true"), True)
        li_keep_shot_s = parse_bool((cfg or {}).get("li_keep_screenshots", "false"), False)
        li_meta_single: Dict[str, Any] = {}
        if input("Tự động Follow LinkedIn (và chụp ảnh minh chứng) ngay bây giờ? (Y/n, mặc định Y): ").strip().lower() != "n":
            ok_li, li_msg = try_auto_linkedin_action(
                li_client,
                action,
                target_url,
                fallback_target=target_username,
                task_id=tid,
                take_screenshot=li_auto_shot_s,
                out_meta=li_meta_single,
            )
            if ok_li:
                did_auto_social = True
                print(f"  {C.GREEN}[✓] {li_msg}{C.RESET}")
                shot_single = safe_str(li_meta_single.get("screenshot_path"), "")
                if not supports_api_check and li_auto_shot_s and shot_single and Path(shot_single).exists():
                    if input(f"Tự động nộp ảnh minh chứng ({Path(shot_single).name}) ngay? (Y/n, mặc định Y): ").strip().lower() != "n":
                        countdown_wait(wait_sec, message=f"Chờ {wait_sec}s trước khi nộp ảnh LinkedIn")
                        sub = client.task_submit_screenshot(tid, shot_single)
                        if sub.get("ok") or sub.get("status_code") == 200:
                            if logger:
                                logger.log_event(tid, platform, action, "submitted", pending_usd=reward_usd, auto_used=True, target=target_url, detail="Đơn lẻ Auto-LI + Ảnh")
                            if not li_keep_shot_s:
                                try:
                                    Path(shot_single).unlink(missing_ok=True)
                                except Exception:
                                    pass
                            return f"Đã Follow LinkedIn & nộp ảnh minh chứng cho #{tid} (pending_review)!"
                        print(f"  {C.YELLOW}[!] Nộp ảnh thất bại: {json.dumps(sub, ensure_ascii=False)}{C.RESET}")
            else:
                print(f"  {C.YELLOW}[!] Không tự động thực hiện LinkedIn được: {li_msg}{C.RESET}")

    if did_auto_social and supports_api_check:
        countdown_wait(wait_sec, message=f"Chờ cooldown {wait_sec}s trước khi gọi api-check")
        res = poll_api_check_with_retries(client, tid, attempts_max=max_try, retry_interval=3)
        if res["outcome"] == "approved":
            rw_val = res.get("reward")
            earned_add = (safe_float(rw_val) / 10000.0) if rw_val is not None else reward_usd
            if logger:
                logger.log_event(tid, platform, action, "approved", reward_usd=earned_add, auto_used=True, target=target_url, detail="Đơn lẻ Auto")
            return f"Hoàn thành & duyệt tự động #{tid}! Thưởng: {fmt_money(earned_add)} | Số dư: {fmt_units_to_usd(res.get('balance'))}"
        if res["outcome"] == "queued":
            if logger:
                logger.log_event(tid, platform, action, "queued", pending_usd=reward_usd, auto_used=True, target=target_url, detail="Đơn lẻ hàng đợi")
            return f"Đã tự động thực hiện & đưa #{tid} vào hàng đợi kiểm tra nền (~{res.get('wait_min')} phút)."
        print(f"{C.YELLOW}[!] api-check chưa duyệt ngay. Bạn có thể thử lại hoặc hủy bên dưới.{C.RESET}")
    elif did_auto_social and not supports_api_check:
        print(f"{C.CYAN}[i] Thao tác {platform} đã hoàn tất tự động. Hãy chụp ảnh màn hình kết quả để nộp bên dưới.{C.RESET}")

    if (not did_auto_social) or (did_auto_social and not supports_api_check):
        if target_url.startswith("http"):
            if input("Mở link nhiệm vụ trên trình duyệt mặc định ngay bây giờ? (Y/n): ").strip().lower() != "n":
                try:
                    webbrowser.open(target_url)
                except Exception:
                    pass
        if not did_auto_social:
            countdown_wait(wait_sec, message=f"Chờ cooldown {wait_sec}s để bạn thao tác trên {platform}")

    while True:
        print("\nChọn bước tiếp theo:")
        if supports_api_check:
            print(f"  [1] Kiểm tra tự động qua API (/api/tasks/{tid}/api-check) [Khuyên dùng]")
        print(f"  [2] Gửi ảnh chụp màn hình (/api/tasks/{tid}/submit)")
        print(f"  [3] Hủy nhiệm vụ (/api/tasks/{tid}/cancel)")
        print("  [0] Giữ trạng thái 'Đang làm' và quay lại Dashboard")

        default_opt = "1" if supports_api_check else "2"
        opt = input(f"Chọn thao tác (mặc định {default_opt}): ").strip() or default_opt

        if opt == "1":
            res = poll_api_check_with_retries(client, tid, attempts_max=max_try, retry_interval=3)
            if res["outcome"] == "approved":
                rw_val = res.get("reward")
                earned_add = (safe_float(rw_val) / 10000.0) if rw_val is not None else reward_usd
                if logger:
                    logger.log_event(tid, platform, action, "approved", reward_usd=earned_add, auto_used=did_auto_social, target=target_url, detail="Đơn lẻ")
                return f"Hoàn thành & duyệt tự động #{tid}! Thưởng: {fmt_money(earned_add)} | Số dư: {fmt_units_to_usd(res.get('balance'))}"
            if res["outcome"] == "queued":
                if logger:
                    logger.log_event(tid, platform, action, "queued", pending_usd=reward_usd, auto_used=did_auto_social, target=target_url, detail="Đơn lẻ hàng đợi")
                return f"Nhiệm vụ #{tid} đã vào hàng đợi kiểm tra nền (dự kiến ~{res.get('wait_min')} phút)."
            print(f"{C.YELLOW}[!] Chưa xác nhận tự động được nhiệm vụ #{tid}. Bạn có thể thử lại, gửi ảnh hoặc hủy.{C.RESET}")

        elif opt == "2":
            shot_path = input("Nhập đường dẫn file ảnh chụp màn hình (.png/.jpg/.webp): ").strip()
            if not shot_path:
                return "Đã bỏ qua gửi ảnh. Nhiệm vụ vẫn đang giữ ở trạng thái 'Đang làm'."
            sub = client.task_submit_screenshot(tid, shot_path)
            if sub.get("ok") or sub.get("status_code") == 200:
                if logger:
                    logger.log_event(tid, platform, action, "submitted", pending_usd=reward_usd, auto_used=did_auto_social, target=target_url, detail="Nộp ảnh đơn lẻ")
                return f"Đã gửi ảnh chụp màn hình cho nhiệm vụ #{tid} (Completion #{comp_id})!"
            return f"Lỗi gửi ảnh nhiệm vụ #{tid}: {json.dumps(sub, ensure_ascii=False)}"

        elif opt == "3":
            can = client.task_cancel(tid)
            if can.get("ok") or can.get("status_code") == 200:
                if logger:
                    logger.log_event(tid, platform, action, "skipped", target=target_url, detail="Hủy đơn lẻ")
                return f"Đã hủy nhiệm vụ #{tid}."
            return f"Lỗi hủy nhiệm vụ #{tid}: {json.dumps(can, ensure_ascii=False)}"

        elif opt == "0":
            return f"Giữ nhiệm vụ #{tid} ở trạng thái đang thực hiện."


# ============================================================================
# KIỂM TRA SỨC KHỎE [H], CÀI ĐẶT NÂNG CAO [S], XUẤT CSV [E] & COOKIE PROMPTS
# ============================================================================

def run_health_check(
    client: PRSocialWebClient,
    ig_client: InstagramWebClient,
    x_client: XWebClient,
    gh_client: GitHubWebClient,
    tt_client: TikTokWebClient,
    li_client: Optional[LinkedInWebClient] = None,
    pause_after: bool = True,
) -> str:
    """Kiểm tra nhanh tình trạng kết nối/Cookie của toàn bộ các nền tảng."""
    W = min(get_term_width(), 100)
    print("\n" + "─" * W)
    print(f"{C.BOLD}{C.CYAN}KIỂM TRA SỨC KHỎE HỆ THỐNG & COOKIE (v{VERSION}){C.RESET}")
    print("─" * W)
    checks = [
        ("PR.SOCIAL Web", client.verify_auth),
        ("Instagram (IG)", ig_client.verify_auth),
        ("X (Twitter)", x_client.verify_auth),
        ("GitHub (GH)", gh_client.verify_auth),
        ("TikTok (Camoufox)", tt_client.verify_auth),
    ]
    if li_client is not None:
        checks.append(("LinkedIn (LI)", li_client.verify_auth))

    ok_count = 0
    for name, fn in checks:
        res = fn()
        if res.get("ok"):
            ok_count += 1
            badge = f"{C.GREEN}[ OK ]{C.RESET}"
        elif res.get("auth_expired"):
            badge = f"{C.RED}[EXP ]{C.RESET}"
        elif res.get("rate_limited"):
            badge = f"{C.YELLOW}[429 ]{C.RESET}"
        else:
            badge = f"{C.DIM}[OFF ]{C.RESET}"
        print(f"  {badge} {C.BOLD}{name:<18}{C.RESET} : {safe_str(res.get('detail'), '-')}")

    print("─" * W)
    msg = f"Health Check: {ok_count}/{len(checks)} dịch vụ sẵn sàng (HTTP: {'curl_cffi' if USING_CURL_CFFI else 'requests'}, Camoufox: {'OK' if USING_CAMOUFOX else 'Thiếu'})"
    print(f"  {C.CYAN}{msg}{C.RESET}")
    if pause_after:
        input("Nhấn Enter để quay lại Dashboard...")
    return msg


def prompt_settings(
    cfg: Dict[str, str],
    config_path: Optional[Path],
    client: PRSocialWebClient,
    ig_client: InstagramWebClient,
    x_client: XWebClient,
    gh_client: GitHubWebClient,
    tt_client: TikTokWebClient,
    li_client: Optional[LinkedInWebClient] = None,
) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CÀI ĐẶT NÂNG CAO (v{VERSION}){C.RESET}")
    print(f"  [1] Proxy (HTTP/SOCKS5)      : {mask_proxy_url(cfg.get('proxy', ''))}")
    print(f"  [2] Thưởng tối thiểu (USD)   : {fmt_money(cfg.get('min_reward', 0))} (0 = lấy hết)")
    print(f"  [3] Ngưỡng Circuit Breaker   : {cfg.get('max_consec_fail', '3')} lần lỗi liên tiếp")
    print(f"  [4] Độ trễ Auto mặc định     : {cfg.get('auto_delay_sec', '3')} giây")
    print(f"  [5] Sắp xếp danh sách task   : {cfg.get('task_sort', 'reward')}")
    print(f"  [6] Chặn media TikTok        : {'BẬT (tăng tốc)' if parse_bool(cfg.get('tt_block_media'), True) else 'TẮT'}")
    print(f"  [7] Âm báo hoàn thành/dừng   : {'BẬT' if parse_bool(cfg.get('sound_alerts'), True) else 'TẮT'}")
    print(f"  [8] Bỏ qua task có cấp level : {'BẬT' if parse_bool(cfg.get('skip_leveled'), False) else 'TẮT'}")
    print(f"  [9] Ngôn ngữ PR.SOCIAL       : {cfg.get('lang', 'vi')}")
    print(f"  [10] Tự nộp ảnh LinkedIn     : {'BẬT' if parse_bool(cfg.get('li_auto_screenshot'), True) else 'TẮT'}")
    print(f"  [11] Lưu giữ ảnh LinkedIn    : {'BẬT' if parse_bool(cfg.get('li_keep_screenshots'), False) else 'TẮT (tự xóa sau nộp)'}")
    print(f"  [12] Chặn media LinkedIn     : {'BẬT' if parse_bool(cfg.get('li_block_media'), True) else 'TẮT'}")
    print("  [0] Quay lại")
    print("─" * 76)

    ch = input("Chọn mục muốn thay đổi: ").strip()
    if ch == "1":
        new_p = input("Nhập Proxy (VD: http://user:pass@ip:port, socks5://ip:port — gõ 'clear' để tắt): ").strip()
        if new_p.lower() == "clear":
            cfg["proxy"] = ""
        elif new_p:
            cfg["proxy"] = new_p
        for cl in (client, ig_client, x_client, gh_client, tt_client, li_client):
            if cl is not None:
                cl.set_proxy(cfg["proxy"])
    elif ch == "2":
        v = input("Nhập thưởng tối thiểu USD (VD: 0.002, Enter giữ nguyên): ").strip()
        if v:
            cfg["min_reward"] = str(max(0.0, safe_float(v, 0.0)))
    elif ch == "3":
        v = input("Nhập số lần lỗi liên tiếp để tạm dừng nền tảng (1-10): ").strip()
        if v:
            cfg["max_consec_fail"] = str(max(1, min(10, safe_int(v, 3))))
    elif ch == "4":
        v = input("Nhập độ trễ nghỉ mặc định giữa các đơn Auto (giây): ").strip()
        if v:
            cfg["auto_delay_sec"] = str(max(0, safe_int(v, 3)))
    elif ch == "5":
        v = input("Nhập kiểu sắp xếp (reward / newest): ").strip().lower()
        if v:
            cfg["task_sort"] = v
    elif ch == "6":
        cur = parse_bool(cfg.get("tt_block_media"), True)
        cfg["tt_block_media"] = "false" if cur else "true"
        tt_client.set_block_media(cfg["tt_block_media"] == "true")
    elif ch == "7":
        cur = parse_bool(cfg.get("sound_alerts"), True)
        cfg["sound_alerts"] = "false" if cur else "true"
    elif ch == "8":
        cur = parse_bool(cfg.get("skip_leveled"), False)
        cfg["skip_leveled"] = "false" if cur else "true"
    elif ch == "9":
        v = input("Nhập mã ngôn ngữ (vi / en / ru): ").strip().lower()
        if v:
            cfg["lang"] = v
            client.lang = v
    elif ch == "10":
        cur = parse_bool(cfg.get("li_auto_screenshot"), True)
        cfg["li_auto_screenshot"] = "false" if cur else "true"
    elif ch == "11":
        cur = parse_bool(cfg.get("li_keep_screenshots"), False)
        cfg["li_keep_screenshots"] = "false" if cur else "true"
    elif ch == "12":
        cur = parse_bool(cfg.get("li_block_media"), True)
        cfg["li_block_media"] = "false" if cur else "true"
        if li_client is not None:
            li_client.set_block_media(cfg["li_block_media"] == "true")
    else:
        return "Không thay đổi cài đặt."

    saved_to = save_config(cfg, config_path=config_path)
    return f"Đã lưu cài đặt nâng cao vào {saved_to.name}!"


def export_session_csv(logger: SessionLogger, out_path_str: str = "") -> str:
    dest = Path(out_path_str.strip()) if out_path_str.strip() else (BASE_DIR / "prsocial_session_history.csv")
    try:
        n = logger.export_csv(dest)
        return f"Đã xuất {n} bản ghi nhật ký ra file CSV: {dest.name}"
    except Exception as exc:
        return f"Lỗi xuất CSV: {exc}"


def prompt_cookie(cfg: Dict[str, str], client: PRSocialWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH WEB CABINET COOKIE (PR.SOCIAL){C.RESET}")
    print(f"Web Cookie hiện tại : {mask_secret(cfg.get('cookie', ''))}")
    print("─" * 76)
    print("Dán chuỗi Cookie từ trình duyệt sau khi đăng nhập https://pr.social.")
    print("(Nhấn Enter để giữ nguyên, gõ 'clear' để xóa)")
    new_cookie = input("Web Cookie: ").strip()
    if new_cookie.lower() == "clear":
        cfg["cookie"] = ""
    elif new_cookie:
        cfg["cookie"] = new_cookie

    saved = save_config(cfg, config_path=config_path)
    client.cookie = cfg["cookie"]
    return f"Đã lưu cấu hình PR.SOCIAL Cookie vào {saved.name}!"


def prompt_ig_cookie(cfg: Dict[str, str], ig_client: InstagramWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH INSTAGRAM COOKIE (TỰ ĐỘNG FOLLOW){C.RESET}")
    print(f"Instagram Cookie hiện tại : {mask_secret(cfg.get('ig_cookie', ''))}")
    print("─" * 76)
    print("Cách 1: Dán trực tiếp chuỗi Cookie từ https://www.instagram.com (cần sessionid, csrftoken).")
    print("Cách 2: Nhập đường dẫn file .har của Instagram để tự động trích xuất Cookie.")
    print("(Nhấn Enter để giữ nguyên, gõ 'clear' để xóa)")
    raw_in = input("Instagram Cookie hoặc đường dẫn .har: ").strip().strip('"').strip("'")
    if raw_in.lower() == "clear":
        cfg["ig_cookie"] = ""
    elif raw_in:
        if raw_in.lower().endswith(".har") and Path(raw_in).exists():
            extracted = extract_ig_cookie_from_har(raw_in)
            if not extracted:
                return f"Không tìm thấy Cookie Instagram trong file {raw_in}."
            cfg["ig_cookie"] = extracted
        else:
            cfg["ig_cookie"] = raw_in

    saved = save_config(cfg, config_path=config_path)
    ig_client.set_cookie(cfg["ig_cookie"])
    uid_info = f" (ds_user_id: {ig_client.get_logged_in_uid()})" if ig_client.get_logged_in_uid() else ""
    return f"Đã lưu Instagram Cookie vào {saved.name}{uid_info}!"


def prompt_x_cookie(cfg: Dict[str, str], x_client: XWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH X / TWITTER COOKIE (TỰ ĐỘNG FOLLOW){C.RESET}")
    print(f"X Cookie hiện tại : {mask_secret(cfg.get('x_cookie', ''))}")
    print("─" * 76)
    print("Cách 1: Dán trực tiếp chuỗi Cookie từ https://x.com (bắt buộc có auth_token và ct0).")
    print("Cách 2: Nhập đường dẫn file .har của X/Twitter để tự động trích xuất Cookie.")
    print("(Nhấn Enter để giữ nguyên, gõ 'clear' để xóa)")
    raw_in = input("X Cookie hoặc đường dẫn .har: ").strip().strip('"').strip("'")
    if raw_in.lower() == "clear":
        cfg["x_cookie"] = ""
    elif raw_in:
        if raw_in.lower().endswith(".har") and Path(raw_in).exists():
            extracted = extract_x_cookie_from_har(raw_in)
            if not extracted:
                return f"Không tìm thấy Cookie X/Twitter trong file {raw_in}."
            cfg["x_cookie"] = extracted
        else:
            cfg["x_cookie"] = raw_in

    saved = save_config(cfg, config_path=config_path)
    x_client.set_cookie(cfg["x_cookie"])
    uid_info = f" (twid: {x_client.get_logged_in_uid()})" if x_client.get_logged_in_uid() else ""
    return f"Đã lưu X Cookie vào {saved.name}{uid_info}!"


def prompt_gh_cookie(cfg: Dict[str, str], gh_client: GitHubWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH GITHUB COOKIE / TOKEN (TỰ ĐỘNG FOLLOW, STAR & FORK){C.RESET}")
    print(f"GitHub Auth hiện tại : {mask_secret(cfg.get('gh_cookie', ''))}")
    print("─" * 76)
    print("Cách 1: Dán chuỗi Cookie từ https://github.com (user_session / dotcom_user).")
    print("Cách 2: Dán GitHub Personal Access Token (ghp_... / github_pat_...).")
    print("Cách 3: Nhập đường dẫn file .har của GitHub để tự động trích xuất Cookie.")
    print("(Nhấn Enter để giữ nguyên, gõ 'clear' để xóa)")
    raw_in = input("GitHub Cookie, Token hoặc đường dẫn .har: ").strip().strip('"').strip("'")
    if raw_in.lower() == "clear":
        cfg["gh_cookie"] = ""
    elif raw_in:
        if raw_in.lower().endswith(".har") and Path(raw_in).exists():
            extracted = extract_gh_cookie_from_har(raw_in)
            if not extracted:
                return f"Không tìm thấy Cookie GitHub trong file {raw_in}."
            cfg["gh_cookie"] = extracted
        else:
            cfg["gh_cookie"] = raw_in

    saved = save_config(cfg, config_path=config_path)
    gh_client.set_cookie(cfg["gh_cookie"])
    u_info = f" (User: {gh_client.get_logged_in_user()})" if gh_client.get_logged_in_user() else ""
    return f"Đã lưu cấu hình GitHub vào {saved.name}{u_info}!"


def prompt_tt_cookie(cfg: Dict[str, str], tt_client: TikTokWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH TIKTOK COOKIE & CAMOUFOX (TỰ ĐỘNG FOLLOW & LIKE){C.RESET}")
    camou_stat = (
        f"{C.GREEN}Đã cài đặt{C.RESET}"
        if USING_CAMOUFOX
        else f"{C.RED}Chưa cài (pip install -U camoufox[geoip] && camoufox fetch){C.RESET}"
    )
    cur_hl = parse_bool(cfg.get("tt_headless", "true"), True)
    cur_bm = parse_bool(cfg.get("tt_block_media", "true"), True)
    print(f"Trạng thái Camoufox    : {camou_stat}")
    print(f"Chế độ chạy Camoufox   : {'Chạy ngầm (Headless)' if cur_hl else 'Hiển thị cửa sổ trình duyệt'}")
    print(f"Chặn video/media stream: {'BẬT (nhanh & nhẹ RAM)' if cur_bm else 'TẮT'}")
    print(f"TikTok Cookie hiện tại : {mask_secret(cfg.get('tt_cookie', ''))}")
    print("─" * 76)
    print("Cách 1: Dán chuỗi Cookie từ https://www.tiktok.com (cần sessionid / sessionid_ss / sid_tt).")
    print("Cách 2: Nhập đường dẫn file .har của TikTok để tự động trích xuất Cookie.")
    print("(Nhấn Enter để giữ nguyên Cookie, gõ 'clear' để xóa)")
    raw_in = input("TikTok Cookie hoặc đường dẫn .har: ").strip().strip('"').strip("'")
    if raw_in.lower() == "clear":
        cfg["tt_cookie"] = ""
    elif raw_in:
        if raw_in.lower().endswith(".har") and Path(raw_in).exists():
            extracted = extract_tt_cookie_from_har(raw_in)
            if not extracted:
                return f"Không tìm thấy Cookie TikTok trong file {raw_in}."
            cfg["tt_cookie"] = extracted
        else:
            cfg["tt_cookie"] = raw_in

    hl_in = input(f"Chạy ngầm Camoufox không hiện cửa sổ? (Y/n, hiện tại: {'Y' if cur_hl else 'N'}): ").strip().lower()
    if hl_in == "n":
        cfg["tt_headless"] = "false"
    elif hl_in == "y":
        cfg["tt_headless"] = "true"

    bm_in = input(f"Chặn tải video/media để tăng tốc? (Y/n, hiện tại: {'Y' if cur_bm else 'N'}): ").strip().lower()
    if bm_in == "n":
        cfg["tt_block_media"] = "false"
    elif bm_in == "y":
        cfg["tt_block_media"] = "true"

    saved = save_config(cfg, config_path=config_path)
    tt_client.set_cookie(cfg["tt_cookie"])
    tt_client.set_headless(parse_bool(cfg["tt_headless"], True))
    tt_client.set_block_media(parse_bool(cfg["tt_block_media"], True))
    uid_info = f" (uid_tt: {tt_client.get_logged_in_uid()})" if tt_client.get_logged_in_uid() else ""
    mode_info = "Headless" if tt_client.headless else "Hiển thị cửa sổ"
    return f"Đã lưu TikTok Cookie & Camoufox ({mode_info}) vào {saved.name}{uid_info}!"


def prompt_li_cookie(cfg: Dict[str, str], li_client: LinkedInWebClient, config_path: Optional[Path] = None) -> str:
    print("\n" + "─" * 76)
    print(f"{C.BOLD}CẤU HÌNH LINKEDIN COOKIE & CAMOUFOX (FOLLOW + AUTO-SCREENSHOT){C.RESET}")
    camou_stat = (
        f"{C.GREEN}Đã cài đặt{C.RESET}"
        if USING_CAMOUFOX
        else f"{C.RED}Chưa cài (pip install -U camoufox[geoip] && camoufox fetch){C.RESET}"
    )
    cur_hl = parse_bool(cfg.get("li_headless", "true"), True)
    cur_bm = parse_bool(cfg.get("li_block_media", "true"), True)
    cur_as = parse_bool(cfg.get("li_auto_screenshot", "true"), True)
    print(f"Trạng thái Camoufox      : {camou_stat}")
    print(f"Chế độ chạy Camoufox     : {'Chạy ngầm (Headless)' if cur_hl else 'Hiển thị cửa sổ trình duyệt'}")
    print(f"Tự chụp & nộp ảnh (PR)   : {'BẬT' if cur_as else 'TẮT'}")
    print(f"Chặn video/media stream  : {'BẬT' if cur_bm else 'TẮT'}")
    print(f"LinkedIn Cookie hiện tại : {mask_secret(cfg.get('li_cookie', ''))}")
    print("─" * 76)
    print("Cách 1: Dán chuỗi Cookie từ https://www.linkedin.com (cần li_at và nên có JSESSIONID).")
    print("Cách 2: Nhập đường dẫn file .har của LinkedIn (VD: linkedin.har) để tự trích xuất Cookie.")
    print("(Nhấn Enter để giữ nguyên Cookie, gõ 'clear' để xóa)")
    raw_in = input("LinkedIn Cookie hoặc đường dẫn .har: ").strip().strip('"').strip("'")
    if raw_in.lower() == "clear":
        cfg["li_cookie"] = ""
    elif raw_in:
        if raw_in.lower().endswith(".har") and Path(raw_in).exists():
            extracted = extract_li_cookie_from_har(raw_in)
            if not extracted:
                return f"Không tìm thấy Cookie LinkedIn trong file {raw_in}."
            cfg["li_cookie"] = extracted
        else:
            cfg["li_cookie"] = raw_in

    hl_in = input(f"Chạy ngầm Camoufox cho LinkedIn? (Y/n, hiện tại: {'Y' if cur_hl else 'N'}): ").strip().lower()
    if hl_in == "n":
        cfg["li_headless"] = "false"
    elif hl_in == "y":
        cfg["li_headless"] = "true"

    as_in = input(f"Tự động chụp ảnh & nộp cho PR.SOCIAL? (Y/n, hiện tại: {'Y' if cur_as else 'N'}): ").strip().lower()
    if as_in == "n":
        cfg["li_auto_screenshot"] = "false"
    elif as_in == "y":
        cfg["li_auto_screenshot"] = "true"

    bm_in = input(f"Chặn tải video/media stream để tăng tốc? (Y/n, hiện tại: {'Y' if cur_bm else 'N'}): ").strip().lower()
    if bm_in == "n":
        cfg["li_block_media"] = "false"
    elif bm_in == "y":
        cfg["li_block_media"] = "true"

    saved = save_config(cfg, config_path=config_path)
    li_client.set_cookie(cfg["li_cookie"])
    li_client.set_headless(parse_bool(cfg["li_headless"], True))
    li_client.set_block_media(parse_bool(cfg["li_block_media"], True))
    hint = f" ({li_client.get_logged_in_hint()})" if li_client.get_logged_in_hint() else ""
    mode_info = "Headless" if li_client.headless else "Hiển thị cửa sổ"
    return f"Đã lưu LinkedIn Cookie & Camoufox ({mode_info}) vào {saved.name}{hint}!"


def run_auto_refresh(
    client: PRSocialWebClient,
    active_tab: str,
    platform_filter: str,
    interval: int = 15,
    ig_client: Optional[InstagramWebClient] = None,
    x_client: Optional[XWebClient] = None,
    gh_client: Optional[GitHubWebClient] = None,
    tt_client: Optional[TikTokWebClient] = None,
    li_client: Optional[LinkedInWebClient] = None,
    cfg: Optional[Dict[str, str]] = None,
    logger: Optional[SessionLogger] = None,
) -> None:
    sort_m = (cfg or {}).get("task_sort", "reward") or "reward"
    try:
        while True:
            data = client.collect_all(platform_filter=platform_filter, sort=sort_m)
            render_cmd_dashboard(
                data,
                active_tab=active_tab,
                platform_filter=platform_filter,
                status_banner=f"CHẾ ĐỘ AUTO-REFRESH ({interval}s/lần) — Nhấn Ctrl+C để quay lại điều khiển",
                ig_client=ig_client,
                x_client=x_client,
                gh_client=gh_client,
                tt_client=tt_client,
                li_client=li_client,
                cfg=cfg,
                logger=logger,
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


def interactive_dashboard(
    client: PRSocialWebClient,
    cfg: Dict[str, str],
    ig_client: InstagramWebClient,
    x_client: XWebClient,
    gh_client: GitHubWebClient,
    tt_client: TikTokWebClient,
    li_client: LinkedInWebClient,
    config_path: Optional[Path] = None,
    logger: Optional[SessionLogger] = None,
    start_queue: bool = False,
    preset_plan: str = "",
    queue_kwargs: Optional[Dict[str, Any]] = None,
) -> None:
    active_tab = "3" if (start_queue or preset_plan) else "1"
    platform_filter = ""
    banner = ""
    q_kw = queue_kwargs or {}

    if not cfg.get("cookie") and not client.har_path:
        banner = prompt_cookie(cfg, client, config_path=config_path)

    data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))

    if start_queue or preset_plan:
        banner = run_continuous_order_queue(
            client,
            data,
            default_platform=platform_filter,
            ig_client=ig_client,
            x_client=x_client,
            gh_client=gh_client,
            tt_client=tt_client,
            li_client=li_client,
            cfg=cfg,
            config_path=config_path,
            logger=logger,
            preset_plan=preset_plan,
            **q_kw,
        )
        if q_kw.get("unattended_cli"):
            return
        data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))

    while True:
        render_cmd_dashboard(
            data,
            active_tab=active_tab,
            platform_filter=platform_filter,
            status_banner=banner,
            ig_client=ig_client,
            x_client=x_client,
            gh_client=gh_client,
            tt_client=tt_client,
            li_client=li_client,
            cfg=cfg,
            logger=logger,
        )
        banner = ""
        try:
            cmd = input(f"\n{C.BOLD}{C.YELLOW}Nhập lệnh > {C.RESET}").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nĐã thoát Dashboard.")
            break

        low = cmd.lower()
        if low in ("0", "q", "quit", "exit"):
            print("Đã thoát Dashboard.")
            break
        elif low in ("1", "2", "3", "4", "5", "6"):
            active_tab = low
        elif low == "n" or low.startswith("n "):
            active_tab = "3"
            inline_plan = cmd[1:].strip() if len(cmd) > 1 else ""
            banner = run_continuous_order_queue(
                client,
                data,
                default_platform=platform_filter,
                ig_client=ig_client,
                x_client=x_client,
                gh_client=gh_client,
                tt_client=tt_client,
                li_client=li_client,
                cfg=cfg,
                config_path=config_path,
                logger=logger,
                preset_plan=inline_plan,
                **{k: v for k, v in q_kw.items() if k != "unattended_cli"},
            )
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
        elif low == "d" or low.startswith("d "):
            active_tab = "3"
            arg_tid = cmd[1:].strip() if len(cmd) > 1 else ""
            banner = run_single_task_workflow(
                client,
                data,
                task_id_input=arg_tid,
                ig_client=ig_client,
                x_client=x_client,
                gh_client=gh_client,
                tt_client=tt_client,
                li_client=li_client,
                cfg=cfg,
                logger=logger,
            )
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
        elif low == "p":
            active_tab = "3"
            pg = max(1, safe_int(input("Nhập số trang muốn tải (VD: 2): ").strip(), 1))
            res = client.fetch_tasks_list(page=pg, platform=platform_filter, sort=cfg.get("task_sort", "reward"))
            raw_rows = ((res.get("list") or {}).get("rows")) or []
            site_kinds = (data.get("task_meta") or {}).get("site_kinds") or {}
            if raw_rows:
                data["tasks"] = [
                    {
                        "id": safe_str(t.get("id"), ""),
                        "platform": canonical_platform(safe_str(t.get("platform"), "")),
                        "action": safe_str(t.get("action"), ""),
                        "label": safe_str(t.get("label"), ""),
                        "target": safe_str(t.get("target"), ""),
                        "reward": safe_float(t.get("reward")),
                        "left": safe_int(t.get("left")),
                        "level": t.get("level"),
                        "locked": bool(t.get("locked")),
                        "api_check": bool(
                            site_kinds.get(
                                f"{canonical_platform(safe_str(t.get('platform'), ''))}:{safe_str(t.get('action'), '').lower()}"
                            )
                        ),
                    }
                    for t in raw_rows
                ]
                banner = f"Đã tải trang {pg} ({len(raw_rows)} nhiệm vụ)."
            else:
                banner = f"Không tải được dữ liệu trang {pg}."
        elif low == "r":
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
            banner = "Đã cập nhật dữ liệu mới nhất từ Web Cabinet!"
        elif low == "a":
            run_auto_refresh(
                client,
                active_tab,
                platform_filter,
                interval=15,
                ig_client=ig_client,
                x_client=x_client,
                gh_client=gh_client,
                tt_client=tt_client,
                li_client=li_client,
                cfg=cfg,
                logger=logger,
            )
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
            banner = "Đã thoát chế độ Auto-Refresh."
        elif low == "h":
            banner = run_health_check(
                client, ig_client, x_client, gh_client, tt_client,
                li_client=li_client, pause_after=True,
            )
        elif low == "s":
            banner = prompt_settings(
                cfg, config_path, client, ig_client, x_client, gh_client, tt_client,
                li_client=li_client,
            )
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
        elif low == "e":
            if logger is None:
                banner = "Chưa khởi tạo bộ ghi nhật ký."
            else:
                banner = export_session_csv(logger)
        elif low == "k":
            banner = prompt_cookie(cfg, client, config_path=config_path)
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
        elif low == "i":
            banner = prompt_ig_cookie(cfg, ig_client, config_path=config_path)
        elif low == "x":
            banner = prompt_x_cookie(cfg, x_client, config_path=config_path)
        elif low == "g":
            banner = prompt_gh_cookie(cfg, gh_client, config_path=config_path)
        elif low == "t":
            banner = prompt_tt_cookie(cfg, tt_client, config_path=config_path)
        elif low == "l":
            banner = prompt_li_cookie(cfg, li_client, config_path=config_path)
        elif low == "j":
            out_path = BASE_DIR / "prsocial_web_export.json"
            out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            banner = f"Đã xuất toàn bộ dữ liệu ra file: {out_path.name}"
        elif low == "f":
            active_tab = "3"
            pf = input("Nhập tên nền tảng cần lọc (VD: ig, li, x, gh, tt, dc, tg — Enter để bỏ lọc): ").strip()
            platform_filter = canonical_platform(pf) if pf else ""
            data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
            banner = f"Đã áp dụng bộ lọc nền tảng: {platform_display_name(platform_filter) if platform_filter else 'Tất cả'}"
        elif low == "w":
            active_tab = "5"
            print("\n" + "─" * 76)
            print(f"{C.BOLD}TẠO LỆNH RÚT TIỀN QUA WEB CABINET{C.RESET}")
            amt_str = input("Nhập số tiền muốn rút (USD): ").strip()
            method = input("Nhập phương thức rút (VD: usdt_bep20, payeer...): ").strip()
            addr = input("Nhập địa chỉ ví nhận tiền: ").strip()
            amt = safe_float(amt_str, 0.0)
            if amt > 0 and method and addr:
                confirm = input(f"Xác nhận rút ${amt:.4f} về {addr} ({method})? (y/N): ").strip().lower()
                if confirm == "y":
                    res = client.web_withdraw(amt, method, addr)
                    banner = f"Kết quả rút tiền: {json.dumps(res, ensure_ascii=False)}"
                    data = client.collect_all(platform_filter=platform_filter, sort=cfg.get("task_sort", "reward"))
                else:
                    banner = "Đã hủy lệnh rút tiền."
            else:
                banner = "Thông tin rút tiền không hợp lệ."
        else:
            banner = "Lệnh không hợp lệ. Chọn 1-6, N, D, I, X, G, T, L, K, H, S, E, P, F, W, R, A, J hoặc 0 để thoát."


# ============================================================================
# ĐIỂM VÀO CHƯƠNG TRÌNH (CLI ĐẦY ĐỦ CHO V15.0 PRO)
# ============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"PR.SOCIAL Web Cabinet CMD Dashboard v{VERSION}")
    parser.add_argument("--config", default="", help="Đường dẫn file cấu hình JSON tùy chỉnh (hỗ trợ chạy đa profile)")
    parser.add_argument("--cookie", default="", help="Web Cabinet Cookie sau khi đăng nhập pr.social")
    parser.add_argument("--ig-cookie", default="", help="Cookie Instagram (sessionid, csrftoken) để tự động Follow")
    parser.add_argument("--ig-har", default="", help="Trích xuất tự động Cookie Instagram từ file .har")
    parser.add_argument("--x-cookie", default="", help="Cookie X/Twitter (auth_token, ct0) để tự động Follow")
    parser.add_argument("--x-har", default="", help="Trích xuất tự động Cookie X/Twitter từ file .har")
    parser.add_argument("--gh-cookie", default="", help="Cookie GitHub (user_session) hoặc Token (ghp_...) để tự động Follow/Star/Fork")
    parser.add_argument("--gh-har", default="", help="Trích xuất tự động Cookie GitHub từ file .har")
    parser.add_argument("--tt-cookie", default="", help="Cookie TikTok (sessionid / sid_tt) để tự động Follow/Like")
    parser.add_argument("--tt-har", default="", help="Trích xuất tự động Cookie TikTok từ file .har")
    parser.add_argument("--li-cookie", default="", help="Cookie LinkedIn (li_at, JSESSIONID) để tự động Follow")
    parser.add_argument("--li-har", default="", help="Trích xuất tự động Cookie LinkedIn từ file .har")
    parser.add_argument("--proxy", default="", help="Proxy HTTP/SOCKS5 dùng chung cho HTTP client & Camoufox")
    parser.add_argument("--tt-show-browser", action="store_true", help="Hiển thị cửa sổ Camoufox khi chạy TikTok")
    parser.add_argument("--tt-keep-media", action="store_true", help="Không chặn video/media stream trên Camoufox TikTok")
    parser.add_argument("--li-show-browser", action="store_true", help="Hiển thị cửa sổ Camoufox khi chạy LinkedIn")
    parser.add_argument("--li-no-auto-shot", action="store_true", help="Tắt tự động chụp ảnh & nộp cho đơn LinkedIn")
    parser.add_argument("--li-keep-shots", action="store_true", help="Giữ lại file ảnh minh chứng LinkedIn sau khi nộp")
    parser.add_argument("--li-nav-retries", type=int, default=None, help="Số lần thử tải lại LinkedIn khi lỗi mạng/NS_ERROR_NET_RESET (1-30, mặc định: config hoặc 10)")
    parser.add_argument("--har", default="", help="Đọc dữ liệu offline PR.SOCIAL từ file .har")
    parser.add_argument("--tab", default="1", choices=["1", "2", "3", "4", "5", "6"], help="Tab mặc định khi mở")
    parser.add_argument("--check", action="store_true", help="Kiểm tra sức khỏe tất cả Cookie/Camoufox rồi thoát")
    parser.add_argument("--export-csv", default="", help="Xuất nhật ký phiên ra file CSV rồi thoát")
    parser.add_argument("--queue", action="store_true", help="Mở trực tiếp chế độ Nhận đơn hàng loạt")
    parser.add_argument("--plan", default="", help="Chỉ tiêu từng nền tảng (VD: 'ig=10,li=5,tt=15,x=5,gh=20')")
    parser.add_argument("--unattended", action="store_true", help="Chạy hàng loạt không cần nhập tay (tự bỏ qua đơn thủ công)")
    parser.add_argument("--schedule", default="", choices=["", "priority", "round_robin", "rr"], help="Chế độ ưu tiên lấy đơn")
    parser.add_argument("--api-only", dest="api_only", action="store_true", default=None, help="Chỉ nhận đơn hỗ trợ api-check / auto-shot")
    parser.add_argument("--allow-manual", dest="api_only", action="store_false", help="Cho phép nhận cả đơn nộp ảnh")
    parser.add_argument("--delay", type=int, default=None, help="Độ trễ nghỉ giữa các đơn Auto (giây)")
    parser.add_argument("--max-orders", type=int, default=None, help="Giới hạn tổng số đơn toàn phiên")
    parser.add_argument("--min-reward", type=float, default=None, help="Lọc bỏ nhiệm vụ có thưởng thấp hơn mức USD này")
    parser.add_argument("--max-fails", type=int, default=None, help="Ngưỡng lỗi liên tiếp kích hoạt Circuit Breaker")
    parser.add_argument("--sort", default="", help="Kiểu sắp xếp danh sách task (reward / newest)")
    parser.add_argument("--once", action="store_true", help="Hiển thị Dashboard 1 lần rồi thoát")
    parser.add_argument("--json", dest="json_out", default="", help="Xuất dữ liệu Dashboard ra file JSON")
    return parser


def main() -> None:
    init_windows_console()
    parser = build_arg_parser()
    args = parser.parse_args()

    config_path = Path(args.config) if args.config else None
    cfg = load_config(config_path=config_path)
    logger = SessionLogger(SESSION_LOG_FILE)

    changed = False
    if args.cookie:
        cfg["cookie"] = args.cookie.strip()
        changed = True
    if args.proxy:
        cfg["proxy"] = args.proxy.strip()
        changed = True
    if args.ig_cookie:
        cfg["ig_cookie"] = args.ig_cookie.strip()
        changed = True
    elif args.ig_har:
        ext_ig = extract_ig_cookie_from_har(args.ig_har)
        if ext_ig:
            cfg["ig_cookie"] = ext_ig
            changed = True
    if args.x_cookie:
        cfg["x_cookie"] = args.x_cookie.strip()
        changed = True
    elif args.x_har:
        ext_x = extract_x_cookie_from_har(args.x_har)
        if ext_x:
            cfg["x_cookie"] = ext_x
            changed = True
    if args.gh_cookie:
        cfg["gh_cookie"] = args.gh_cookie.strip()
        changed = True
    elif args.gh_har:
        ext_gh = extract_gh_cookie_from_har(args.gh_har)
        if ext_gh:
            cfg["gh_cookie"] = ext_gh
            changed = True
    if args.tt_cookie:
        cfg["tt_cookie"] = args.tt_cookie.strip()
        changed = True
    elif args.tt_har:
        ext_tt = extract_tt_cookie_from_har(args.tt_har)
        if ext_tt:
            cfg["tt_cookie"] = ext_tt
            changed = True
    if args.li_cookie:
        cfg["li_cookie"] = args.li_cookie.strip()
        changed = True
    elif args.li_har:
        ext_li = extract_li_cookie_from_har(args.li_har)
        if ext_li:
            cfg["li_cookie"] = ext_li
            changed = True
    if args.li_no_auto_shot:
        cfg["li_auto_screenshot"] = "false"
        changed = True
    if args.li_keep_shots:
        cfg["li_keep_screenshots"] = "true"
        changed = True
    if args.li_nav_retries is not None:
        cfg["li_nav_retries"] = str(max(1, min(30, safe_int(args.li_nav_retries, 10))))
        changed = True
    if changed:
        save_config(cfg, config_path=config_path)

    if args.export_csv:
        print(export_session_csv(logger, args.export_csv))
        return

    proxy = cfg.get("proxy", "")
    client = PRSocialWebClient(cookie=cfg["cookie"], har_path=args.har, lang=cfg["lang"], proxy=proxy)
    ig_client = InstagramWebClient(cookie=cfg.get("ig_cookie", ""), proxy=proxy)
    x_client = XWebClient(cookie=cfg.get("x_cookie", ""), proxy=proxy)
    gh_client = GitHubWebClient(cookie=cfg.get("gh_cookie", ""), proxy=proxy)

    tt_headless = parse_bool(cfg.get("tt_headless", "true"), True)
    if args.tt_show_browser:
        tt_headless = False
    tt_block_media = parse_bool(cfg.get("tt_block_media", "true"), True)
    if args.tt_keep_media:
        tt_block_media = False

    def _persist_tt_cookie(new_cookie: str) -> None:
        cfg["tt_cookie"] = new_cookie
        save_config(cfg, config_path=config_path)

    tt_client = TikTokWebClient(
        cookie=cfg.get("tt_cookie", ""),
        headless=tt_headless,
        block_media=tt_block_media,
        proxy=proxy,
        on_cookie_update=_persist_tt_cookie,
    )

    li_headless = parse_bool(cfg.get("li_headless", "true"), True)
    if args.li_show_browser:
        li_headless = False
    li_block_media = parse_bool(cfg.get("li_block_media", "true"), True)

    def _persist_li_cookie(new_cookie: str) -> None:
        cfg["li_cookie"] = new_cookie
        save_config(cfg, config_path=config_path)

    li_nav_retries = max(1, min(30, safe_int(cfg.get("li_nav_retries", "10"), 10)))
    li_client = LinkedInWebClient(
        cookie=cfg.get("li_cookie", ""),
        headless=li_headless,
        block_media=li_block_media,
        proxy=proxy,
        nav_retries=li_nav_retries,
        on_cookie_update=_persist_li_cookie,
    )

    try:
        if args.check:
            run_health_check(
                client, ig_client, x_client, gh_client, tt_client,
                li_client=li_client, pause_after=False,
            )
            return

        if args.once or args.json_out:
            data = client.collect_all(sort=args.sort or cfg.get("task_sort", "reward"))
            render_cmd_dashboard(
                data,
                active_tab=args.tab,
                do_clear=False,
                ig_client=ig_client,
                x_client=x_client,
                gh_client=gh_client,
                tt_client=tt_client,
                li_client=li_client,
                cfg=cfg,
                logger=logger,
            )
            if args.json_out:
                Path(args.json_out).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"\n[+] Đã xuất JSON ra: {args.json_out}")
            return

        queue_kwargs = {
            "unattended_cli": bool(args.unattended),
            "schedule_cli": args.schedule,
            "api_only_cli": args.api_only,
            "delay_cli": args.delay,
            "max_orders_cli": args.max_orders,
            "min_reward_cli": args.min_reward,
            "max_fails_cli": args.max_fails,
            "sort_cli": args.sort,
        }

        interactive_dashboard(
            client,
            cfg,
            ig_client=ig_client,
            x_client=x_client,
            gh_client=gh_client,
            tt_client=tt_client,
            li_client=li_client,
            config_path=config_path,
            logger=logger,
            start_queue=args.queue or args.unattended,
            preset_plan=args.plan,
            queue_kwargs=queue_kwargs,
        )
    finally:
        tt_client.close()
        li_client.close()
        for cl in (client, ig_client, x_client, gh_client, li_client):
            cl.close_session()


if __name__ == "__main__":
    main()
