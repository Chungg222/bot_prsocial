"""Kiểm tra key của bot qua API WebKey."""

import re
import time
from datetime import datetime
from urllib.parse import urlsplit

import requests


UNAVAILABLE = "Tạm thời không xác thực được với WebKey. Vui lòng thử lại sau."
DENIED = {
    "expired": "Key WebKey đã hết hạn.",
    "revoked": "Key WebKey đã bị thu hồi.",
    "active": "Key WebKey đã đạt giới hạn thiết bị.",
}


def verify_endpoint(url):
    origin = urlsplit(url)
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path not in {"", "/"} or origin.query or origin.fragment):
        raise ValueError("WEBKEY_URL phải là địa chỉ gốc HTTPS của WebKey.")
    return origin.geturl().rstrip("/") + "/api/verify"


class WebKeyGate:
    def __init__(self, session, url, key, owner_id):
        self.url = verify_endpoint(url)
        if not re.fullmatch(r"[A-Z0-9-]{4,64}", key.upper()):
            raise ValueError("WEBKEY_LICENSE_KEY không đúng định dạng WebKey.")
        self.session = session
        self.payload = {"key": key.upper(), "deviceId": f"prsocial-telegram-{owner_id}",
                        "deviceName": "Bot Telegram PR.SOCIAL", "product": "prsocial-telegram-bot"}
        self.next_check = 0
        self.message = UNAVAILABLE

    def denial(self):
        if time.monotonic() < self.next_check:
            return self.message
        self.message, seconds = self._verify()
        self.next_check = time.monotonic() + seconds
        return self.message

    def _verify(self):
        try:
            response = self.session.post(self.url, json=self.payload, timeout=(3, 5), allow_redirects=False)
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                return UNAVAILABLE, max(5, int(retry)) if re.fullmatch(r"[0-9]{1,6}", retry) else 30
            if response.status_code not in {200, 400, 403, 404}:
                return UNAVAILABLE, 5
            data = response.json()
            if not isinstance(data, dict):
                return UNAVAILABLE, 5
            if response.status_code == 403:
                return DENIED.get(data.get("status"), "WebKey từ chối key của bot."), 30
            if response.status_code in {400, 404}:
                return "Key WebKey không hợp lệ hoặc không tồn tại.", 30
            if data.get("ok") is not True or data.get("valid") is not True or data.get("status") != "active":
                return UNAVAILABLE, 5
            expires_at = data["expiresAt"]
            if expires_at is None:
                return None, 60
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                return UNAVAILABLE, 5
            remaining = expiry.timestamp() - time.time()
            if remaining <= 0:
                return DENIED["expired"], 30
            return None, min(60, remaining)
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
            return UNAVAILABLE, 5
