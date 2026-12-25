"""Authenticated credential envelopes, scoped to owner, account and version."""
import base64
import json
import os
import re
from dataclasses import dataclass
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


@dataclass(frozen=True)
class UserContext:
    bot_id: int
    user_id: int
    chat_id: int
    thread_id: int
    update_id: int

    def __post_init__(self):
        if self.user_id <= 0 or self.user_id != self.chat_id:
            raise ValueError("private_chat_required")


class Vault:
    def __init__(self, keys: dict[str, str], current: str):
        self.keys = {}
        for label, value in keys.items():
            key = base64.b64decode(value, altchars=b"-_", validate=True)
            if len(key) != 32 or len(set(key)) < 8:
                raise ValueError("invalid_encryption_key")
            self.keys[label] = AESGCM(key)
        if current not in self.keys:
            raise ValueError("unknown_key_version")
        self.current = current

    @staticmethod
    def scope(owner: int, account: UUID, version: int) -> bytes:
        return f"telegram-ig/v1/{owner}/{account}/{version}".encode()

    def seal(self, owner, account, version, material):
        nonce = os.urandom(12)
        payload = json.dumps(material, separators=(",", ":")).encode()
        return self.current, nonce + self.keys[self.current].encrypt(nonce, payload, self.scope(owner, account, version))

    def open(self, owner, account, version, key_id, envelope):
        plaintext = self.keys[key_id].decrypt(envelope[:12], envelope[12:], self.scope(owner, account, version))
        return json.loads(plaintext)


def instagram_cookie(text: str) -> tuple[str, str]:
    """Import an explicitly supplied Netscape export for Instagram only."""
    if not text or len(text.encode()) > 32768:
        raise ValueError("invalid_cookie_size")
    cookies = {}
    for line in text.splitlines():
        line = line.removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7 or fields[0].lower().lstrip(".") not in {"instagram.com", "www.instagram.com"}:
            raise ValueError("invalid_cookie_domain_or_format")
        name, value = fields[5:]
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name)
                or not re.fullmatch(r"[!-:<-~]{1,4096}", value)
                or name in cookies and cookies[name] != value):
            raise ValueError("invalid_cookie_value")
        cookies[name] = value
    uid = cookies.get("ds_user_id", "")
    if not re.fullmatch(r"[1-9][0-9]{0,29}", uid) or not all(cookies.get(k) for k in ("csrftoken", "sessionid")):
        raise ValueError("incomplete_instagram_session")
    return uid, "; ".join(f"{k}={v}" for k, v in cookies.items())
