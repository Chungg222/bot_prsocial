import asyncio
import hashlib
import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from redis.asyncio import Redis

from .config import Settings
from .database import install_account, require_bot
from .instagram import InstagramAdapter
from .security import instagram_cookie


def create_app():
    settings = Settings.load()

    @asynccontextmanager
    async def lifespan(app):
        app.state.pool = await asyncpg.create_pool(settings.database, min_size=1, max_size=5)
        app.state.redis = Redis.from_url(settings.redis, socket_connect_timeout=2, socket_timeout=2)
        try:
            await require_bot(app.state.pool, int(settings.token.partition(":")[0]))
            yield
        finally:
            await app.state.pool.close()
            await app.state.redis.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    slots = asyncio.Semaphore(2)

    @app.get("/live")
    async def live():
        return {"live": True}

    @app.get("/ready")
    async def ready():
        try:
            async with asyncio.timeout(3):
                await app.state.pool.fetchval("SELECT 1 FROM schema_versions LIMIT 1")
                await app.state.redis.ping()
        except Exception:
            raise HTTPException(503, "dependency_unavailable") from None
        return {"ready": True}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        pool = app.state.pool
        lines = [f"telegram_workers_recent {await pool.fetchval('SELECT total FROM operational_worker_count')}"]
        for name, view in (("jobs", "operational_job_counts"), ("deliveries", "operational_delivery_counts")):
            for row in await pool.fetch(f"SELECT state,total FROM {view}"):
                lines.append(f'telegram_{name}{{state="{row["state"]}"}} {row["total"]}')
        return "\n".join(lines)+"\n"

    @app.get("/connect", response_class=HTMLResponse)
    async def page():
        return HTMLResponse((Path(__file__).with_name("connect.html")).read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "X-Content-Type-Options": "nosniff"})

    @app.post("/connect")
    async def connect(request: Request):
        if request.headers.get("origin") != settings.portal or request.headers.get("content-type") != "application/json":
            raise HTTPException(403)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise HTTPException(413)
            body.extend(chunk)
        try:
            data = json.loads(body)
            identity = safe_parse_webapp_init_data(settings.token, data["init"])
            owner = identity.user.id
            if owner not in settings.allowed or not 0 <= time.time()-identity.auth_date.timestamp() <= 300:
                raise ValueError()
            alias = data["alias"].lower()
            if not re.fullmatch(r"[a-z0-9_.]{1,30}", alias) or data["consent"] is not True:
                raise ValueError()
            uid, cookie = instagram_cookie(data["cookies"])
            route = data.get("route", "")
            if route and route not in settings.routes:
                raise ValueError()
            if not re.fullmatch(r"prsa_[A-Za-z0-9_-]{1,250}", data["pr_token"]):
                raise ValueError()
            if not re.fullmatch(r"[A-Z0-9-]{4,64}", data["webkey"]):
                raise ValueError()
            digest = hashlib.sha256(data["ticket"].encode()).digest()
            material = dict(cookie=cookie, route=route, pr_token=data["pr_token"], webkey=data["webkey"])
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, "invalid_connection_request") from None
        pool = app.state.pool
        if slots.locked():
            raise HTTPException(429, "try_later")
        async with slots:
            consumed = await pool.fetchval("""DELETE FROM connection_requests WHERE owner=$1 AND digest=$2
                AND expires>now() AND EXISTS(SELECT FROM tenants WHERE id=$1 AND NOT suspended) RETURNING owner""", owner, digest)
            if not consumed:
                raise HTTPException(403, "expired_or_used")
            adapter = InstagramAdapter(dict(alias=alias, external_id=uid, owner=owner), material, settings)
            try:
                await asyncio.to_thread(adapter.identity)
                ready = await asyncio.to_thread(adapter.linked_and_confirmed)
                async with pool.acquire() as db, db.transaction():
                    await install_account(db, settings.vault, owner, alias, uid, material, verified=ready)
            except Exception:
                raise HTTPException(409, "could_not_verify_or_connect") from None
            finally:
                adapter.close()
        return {"connected": True, "ready": ready}

    return app
