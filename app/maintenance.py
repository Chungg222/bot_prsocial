"""Offline administration. Does not read a live SQLite file through the bot."""
import argparse
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import asyncpg
from cryptography.fernet import Fernet

from ig_engine import parse_cookie_header
from .database import install_account, live_job
from .security import Vault, instagram_cookie


def backup(source, destination):
    # SQLite backup includes committed WAL pages. Never overwrite either input or backup.
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        src = sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro", uri=True)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("backup_verification_failed")
        finally:
            src.close()
            dst.close()
    except BaseException:
        Path(destination).unlink(missing_ok=True)
        raise


async def import_profile_settings(db, src, tables, allowed):
    """Restore policy even for profiles with no Instagram account in the snapshot."""
    owners = {owner for owner, in src.execute("SELECT user_id FROM profiles") if owner in allowed}
    blocked = set()
    subscribers = set()
    for table, members in (("blocked_users", blocked), ("instagram_log_subscribers", subscribers)):
        if table in tables:
            members.update(owner for owner, in src.execute(f"SELECT user_id FROM {table}") if owner in allowed)
    queues = {}
    if "instagram_queue" in tables:
        for owner, raw in src.execute("SELECT user_id,state FROM instagram_queue"):
            if owner not in allowed:
                continue
            state = json.loads(raw)
            if not isinstance(state, dict):
                raise ValueError("invalid_legacy_queue")
            if state.get("assignment") is not None:
                raise ValueError("reconcile_legacy_assignment_first")
            queues[owner] = state

    for owner in sorted(owners | blocked | subscribers | queues.keys()):
        state = queues.get(owner, {})
        mode, quota, delay = state.get("mode", "mixed"), state.get("quota", 1), state.get("delay", 15)
        if (mode not in ("like", "follow", "mixed") or type(quota) is not int or not 1 <= quota <= 100
                or type(delay) is not int or not 0 <= delay <= 3600):
            raise ValueError("legacy_settings_out_of_range")
        await db.execute("""INSERT INTO tenants(id,mode,quota,delay_seconds,show_logs,suspended)
            VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING""",
                         owner, mode, quota, max(5, delay), owner in subscribers, owner in blocked)
        # Keep newer settings. Apply a legacy block once even to a preexisting profile.
        first = await db.fetchval("""INSERT INTO legacy_imports VALUES ('prsocial:profile',$1,'policy','reviewed')
            ON CONFLICT DO NOTHING RETURNING true""", owner)
        if first and owner in blocked:
            await db.fetchval("SELECT id FROM tenants WHERE id=$1 FOR UPDATE", owner)
            if await live_job(db, owner):
                raise ValueError("reconcile_destination_job_first")
            await db.execute("UPDATE tenants SET suspended=true WHERE id=$1", owner)


async def import_backup(db, vault, path, allowed):
    """Classify upstream records conservatively. No jobs or reports are replayed."""
    src = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if src.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("invalid_backup")
        if "user_cookies" in tables and {"profiles", "instagram_accounts"} <= tables:
            raise ValueError("ambiguous_sqlite_schema")
        if "user_cookies" in tables:
            kind = "yt-dlp-telegram"
            fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(os.environ["LEGACY_SECRET_KEY"].encode()).digest()))
            rows = src.execute("SELECT user_id,cookie_data FROM user_cookies")
        elif {"profiles", "instagram_accounts"} <= tables:
            kind = "prsocial"
            if "instagram_order_reports" in tables and src.execute("SELECT 1 FROM instagram_order_reports LIMIT 1").fetchone():
                raise ValueError("settle_legacy_reports_first")
            rows = src.execute("""SELECT a.user_id,a.username,a.cookie,a.proxy,p.api_token,p.webkey
                FROM instagram_accounts a LEFT JOIN profiles p ON p.user_id=a.user_id ORDER BY a.user_id,a.username""")
        else:
            raise ValueError("unsupported_sqlite_schema")
        count = 0
        async with db.transaction():
            if kind == "prsocial":
                await import_profile_settings(db, src, tables, allowed)
            for row in rows:
                owner = row[0]
                if owner not in allowed:
                    continue
                material = None
                if kind == "yt-dlp-telegram":
                    # Decrypt under original key, never guess the platform from username alone.
                    raw = fernet.decrypt(row[1]).decode()
                    alias = "legacy"
                    try:
                        uid, cookie = instagram_cookie(raw)
                    except ValueError:
                        uid = None
                    # No verified alias, PR grant or WebKey in this format. Never enable it for Auto.
                    if uid:
                        alias = "legacy_" + uid
                        material = {"cookie": cookie}
                else:
                    _, alias, cookie, proxy, pr, license_key = row
                    uid = parse_cookie_header(cookie).get("ds_user_id", "")
                    if uid.isdecimal() and pr and license_key and not proxy:
                        material = dict(cookie=cookie, route="", pr_token=pr, webkey=license_key)
                await db.execute("INSERT INTO tenants(id) VALUES ($1) ON CONFLICT DO NOTHING", owner)
                marked = await db.fetchval("""INSERT INTO legacy_imports VALUES ($1,$2,$3,'reconnect')
                    ON CONFLICT DO NOTHING RETURNING true""", kind, owner, alias)
                if not marked:
                    continue
                if await db.fetchval("SELECT suspended FROM tenants WHERE id=$1", owner):
                    await db.execute("""UPDATE legacy_imports SET outcome='suspended' WHERE
                        source=$1 AND owner=$2 AND identity=$3""", kind, owner, alias)
                    count += 1
                    continue
                if material:
                    if await db.fetchval("SELECT EXISTS(SELECT FROM accounts WHERE owner=$1 AND (alias=$2 OR external_id=$3))",
                                         owner, alias, uid):
                        continue  # Never overwrite a more recently connected account.
                    if "pr_token" in material:
                        aid = await install_account(db, vault, owner, alias, uid, material)
                    else:
                        aid = uuid4()
                        kid, envelope = vault.seal(owner, aid, 1, material)
                        await db.execute("""INSERT INTO accounts(id,owner,platform,external_id,alias,version,state)
                            VALUES($1,$2,'instagram',$3,$4,1,'validation_required')""", aid, owner, uid, alias)
                        await db.execute("INSERT INTO credentials(owner,account,version,key_id,envelope) VALUES($1,$2,1,$3,$4)",
                                         owner, aid, kid, envelope)
                    await db.execute("UPDATE accounts SET state='validation_required' WHERE owner=$1 AND id=$2", owner, aid)
                    await db.execute("UPDATE legacy_imports SET outcome='validation_required' WHERE source=$1 AND owner=$2 AND identity=$3",
                                     kind, owner, alias)
                count += 1
        return count
    finally:
        src.close()


async def rotate(db, vault):
    count = 0
    while True:
        async with db.transaction():
            rows = await db.fetch("SELECT * FROM credentials WHERE key_id<>$1 LIMIT 50 FOR UPDATE", vault.current)
            for r in rows:
                scope = r["owner"], r["account"], r["version"]
                kid, data = vault.seal(*scope, vault.open(*scope, r["key_id"], r["envelope"]))
                await db.execute("UPDATE credentials SET key_id=$4,envelope=$5 WHERE owner=$1 AND account=$2 AND version=$3",
                                 *scope, kid, data)
            count += len(rows)
            if not rows:
                return count


async def run(args):
    if args.action == "backup":
        backup(*args.files)
        return
    db = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        if args.action == "prune":
            async with db.transaction():
                await db.execute("DELETE FROM connection_requests WHERE expires<now()")
                await db.execute("DELETE FROM callback_tokens WHERE expires<now()")
                await db.execute("DELETE FROM processed_updates WHERE created_at<now()-interval '7 days'")
                await db.execute("DELETE FROM handled_updates WHERE handled_at<now()-interval '7 days'")
                await db.execute("DELETE FROM job_events WHERE at<now()-interval '30 days'")
                await db.execute("DELETE FROM worker_heartbeats WHERE seen_at<now()-interval '7 days'")
                await db.execute("""DELETE FROM jobs WHERE state IN ('completed','failed','cancelled')
                    AND created_at<now()-interval '90 days' AND NOT EXISTS(SELECT FROM
                    delivery_records d WHERE d.job=jobs.id AND d.state IN ('pending','sending'))""")
            return
        vault = Vault(json.loads(os.environ["CREDENTIAL_KEYS"]), os.environ["ACTIVE_KEY"])
        if args.action == "rotate":
            print("rotated:", await rotate(db, vault))
        elif args.action == "import":
            source, dest = args.files
            backup(source, dest)
            allowed = {int(i) for i in os.environ["ALLOWED_TELEGRAM_IDS"].split(",")}
            print("classified:", await import_backup(db, vault, dest, allowed))
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("backup", "import", "rotate", "prune"))
    parser.add_argument("files", nargs="*")
    asyncio.run(run(parser.parse_args()))
