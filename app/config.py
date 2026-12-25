import json
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .security import Vault


@dataclass(repr=False)
class Settings:
    database: str
    redis: str
    token: str
    portal: str
    webkey: str
    allowed: frozenset[int]
    vault: Vault | None
    routes: dict = field(default_factory=dict)
    active: int = 4
    queued: int = 100
    admins: frozenset[int] = frozenset()

    @classmethod
    def load(cls, role="portal"):
        e = os.environ
        portal = e["PORTAL_ORIGIN"].rstrip("/")
        for url in (portal, e["WEBKEY_URL"]):
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path.strip("/") or parsed.fragment or parsed.query):
                raise ValueError("invalid_https_origin")
        allowed = frozenset(int(x) for x in e["ALLOWED_TELEGRAM_IDS"].split(","))
        if not allowed or min(allowed) < 1:
            raise ValueError("invalid_allowlist")
        active, queued = int(e.get("MAX_GLOBAL_ACTIVE_JOBS", 4)), int(e.get("MAX_GLOBAL_QUEUED_JOBS", 100))
        if not 1 <= active <= 32 or not active <= queued <= 10000:
            raise ValueError("invalid_worker_limits")
        needs_credentials = role in {"turn", "portal"}
        vault = Vault(json.loads(e["CREDENTIAL_KEYS"]), e["ACTIVE_KEY"]) if needs_credentials else None
        token = e["BOT_TOKEN"] if role in {"gateway", "portal"} else ""
        if role in {"gateway","portal"} and not re.fullmatch(r"[1-9][0-9]+:[A-Za-z0-9_-]{30,}", token):
            raise ValueError("invalid_bot_token")
        return cls(e["DATABASE_URL"], e.get("REDIS_URL", ""), token,
                   portal, e["WEBKEY_URL"], allowed, vault,
                   json.loads(e.get("PROXY_ROUTES") or "{}") if needs_credentials else {}, active, queued,
                   frozenset(int(x) for x in e.get("ADMIN_TELEGRAM_IDS", "").split(",") if x) & allowed)
