"""PostgreSQL transaction boundaries. Worker authority is (owner, job, fence)."""
import hashlib
from pathlib import Path
from uuid import uuid4

import asyncpg


ACTIVE = ("validating", "taking", "acting", "reporting")
FINAL = ("completed", "failed", "cancelled")
SCHEDULER_LOCK = 73421001


async def require_bot(db, bot_id):
    if await db.fetchval("SELECT bot_id FROM platform_identity WHERE singleton") != bot_id:
        raise ValueError("bot_database_identity_mismatch")


async def migrate(db, *, bot_id=None):
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock($1)", SCHEDULER_LOCK)
        await db.execute("CREATE TABLE IF NOT EXISTS schema_versions (name text PRIMARY KEY, digest text NOT NULL)")
        for path in sorted((Path(__file__).resolve().parent.parent / "migrations").glob("*.sql")):
            sql = path.read_text(encoding="utf-8")
            digest = hashlib.sha256(sql.encode()).hexdigest()
            existing = await db.fetchval("SELECT digest FROM schema_versions WHERE name=$1", path.name)
            if existing is None:
                await db.execute(sql)
                await db.execute("INSERT INTO schema_versions VALUES ($1,$2)", path.name, digest)
            elif existing != digest:
                raise RuntimeError("changed_migration")
        if bot_id is not None:
            await db.execute("INSERT INTO platform_identity(bot_id) VALUES ($1) ON CONFLICT DO NOTHING", bot_id)
            await require_bot(db, bot_id)


async def accounts(db, owner):
    return await db.fetch("SELECT id,alias,platform,state,version FROM accounts WHERE owner=$1 ORDER BY alias", owner)


async def install_account(db, vault, owner, alias, external_id, material, *, verified=False):
    """Caller holds transaction; never replace an account while its run can resume."""
    if not await db.fetchval("SELECT id FROM tenants WHERE id=$1 AND NOT suspended FOR UPDATE", owner):
        raise ValueError("inactive_tenant")
    if await live_job(db, owner):
        raise ValueError("stop_run_before_replacing_session")
    fingerprint = hashlib.sha256(material["pr_token"].encode()).digest()
    same_key = await db.fetchval("""UPDATE tenants SET pr_fingerprint=$2 WHERE id=$1
        AND (pr_fingerprint IS NULL OR pr_fingerprint=$2 OR NOT EXISTS(
        SELECT FROM accounts WHERE owner=$1 AND state<>'revoked')) RETURNING true""", owner, fingerprint)
    if not same_key:
        raise ValueError("disconnect_before_changing_pr_key")
    existing = await db.fetchrow("SELECT id,version FROM accounts WHERE owner=$1 AND platform='instagram' AND external_id=$2",
                                 owner, external_id)
    if not existing and await db.fetchval("SELECT count(*) FROM accounts WHERE owner=$1", owner) >= 50:
        raise ValueError("account_capacity")
    account = existing["id"] if existing else uuid4()
    version = existing["version"] + 1 if existing else 1
    key_id, envelope = vault.seal(owner, account, version, material)
    await db.execute("""INSERT INTO accounts(id,owner,platform,external_id,alias,version,state)
        VALUES ($1,$2,'instagram',$3,$4,$5,$6) ON CONFLICT(id) DO UPDATE SET
        alias=excluded.alias,version=excluded.version,state=excluded.state,available_at=now()""",
                     account, owner, external_id, alias, version, "active" if verified else "validation_required")
    await db.execute("DELETE FROM credentials WHERE owner=$1 AND account=$2", owner, account)
    await db.execute("INSERT INTO credentials(owner,account,version,key_id,envelope) VALUES ($1,$2,$3,$4,$5)",
                     owner, account, version, key_id, envelope)
    return account


async def live_job(db, owner):
    return await db.fetchrow("SELECT * FROM jobs WHERE owner=$1 AND state<>ALL($2::text[])",
                             owner, list(FINAL))


async def submit(db, owner, target, capacity, *, validate_alias=None, link=False):
    # Short shared admission gate, never used for external work.
    await db.execute("SELECT pg_advisory_xact_lock($1)", SCHEDULER_LOCK)
    await db.fetchval("SELECT id FROM tenants WHERE id=$1 FOR UPDATE", owner)
    if existing := await live_job(db, owner):
        return f"Phiên hiện tại: {existing['id']} ({existing['state']})."
    selected = None
    if validate_alias is not None:
        selected = await db.fetchval("""SELECT id FROM accounts WHERE owner=$1 AND alias=$2 AND state<>'revoked'""",
                                     owner, validate_alias)
        if not selected:
            return "Không có tài khoản cần xác minh."
    elif not await db.fetchval("SELECT EXISTS(SELECT FROM accounts WHERE owner=$1 AND state='active')", owner):
        return "Chưa có tài khoản sẵn sàng. Dùng /connect."
    if await db.fetchval("SELECT count(*) FROM jobs WHERE state<>ALL($1::text[])", [*FINAL, "uncertain"]) >= capacity:
        return "Hàng đợi đầy."
    job = uuid4()
    await db.execute("""INSERT INTO jobs(id,owner,target_count,state,operation_type,account)
        VALUES ($1,$2,$3,'queued',$4,$5)""", job, owner, target,
                     "link_account" if link else "validate_session" if validate_alias is not None else "auto_ig", selected)
    return f"Đã xếp hàng phiên {job}."


class StaleLease(Exception):
    pass


class Scheduler:
    def __init__(self, pool, capacity=4, lease_seconds=90):
        self.pool = pool
        self.capacity = capacity
        self.lease_seconds = lease_seconds

    async def claim(self):
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock($1)", SCHEDULER_LOCK)
            await db.execute("""UPDATE jobs SET state=CASE WHEN state='validating' AND NOT stop_requested THEN 'queued'
                WHEN state='validating' THEN 'cancelled' ELSE 'uncertain' END,
                error_code='lease_expired', lease_until=NULL, fence=fence+1
                WHERE lease_until<=now() AND state=ANY($1::text[])""", list(ACTIVE))
            if await db.fetchval("SELECT count(*) FROM jobs WHERE state=ANY($1::text[])", list(ACTIVE)) >= self.capacity:
                return None
            job = await db.fetchrow("""SELECT j.* FROM jobs j JOIN tenants t ON t.id=j.owner
                WHERE (j.state='awaiting_report' OR (j.state='queued' AND NOT t.suspended)) AND j.due<=now()
                ORDER BY t.served_at,j.created_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED""")
            if not job:
                return None
            owner = job["owner"]
            prefs = await db.fetchrow("UPDATE tenants SET served_at=now() WHERE id=$1 RETURNING quota,mode,delay_seconds", owner)
            if job["state"] == "awaiting_report":
                row = await db.fetchrow("""UPDATE jobs SET state='reporting',fence=fence+1,
                    lease_until=now()+make_interval(secs=>$2) WHERE id=$1 RETURNING *""", job["id"], self.lease_seconds)
                alias = await db.fetchval("SELECT alias FROM accounts WHERE owner=$1 AND id=$2", owner, job["account"])
                return dict(row, alias=alias, **dict(prefs))
            account = await db.fetchrow("""SELECT id,alias,external_id,version FROM accounts
                WHERE owner=$1 AND (($5 AND id=$2 AND state<>'revoked') OR
                    (NOT $5 AND state='active' AND available_at<=now()))
                ORDER BY CASE WHEN $2::uuid IS NULL AND id=(SELECT default_account FROM tenants WHERE id=$1) THEN 0
                              WHEN id=$2 AND $3::int<$4::int THEN 0
                              WHEN id>$2 THEN 1 WHEN id=$2 THEN 3 ELSE 2 END,id LIMIT 1""",
                                        owner, job["account"], job["issued"], prefs["quota"], job["operation_type"] != "auto_ig")
            if not account:
                earliest = await db.fetchval("SELECT min(available_at) FROM accounts WHERE owner=$1 AND state='active'", owner)
                if earliest:
                    await db.execute("UPDATE jobs SET due=$2 WHERE id=$1", job["id"], earliest)
                else:
                    await db.execute("UPDATE jobs SET state='failed',error_code='no_ready_accounts' WHERE id=$1", job["id"])
                return None
            issued = job["issued"] if job["account"] == account["id"] and job["issued"] < prefs["quota"] else 0
            row = await db.fetchrow("""UPDATE jobs SET state='validating',fence=fence+1,attempts=attempts+1,
                lease_until=now()+make_interval(secs=>$2),account=$3,credential_version=$4,
                session_id=(SELECT id FROM auth_sessions WHERE owner=jobs.owner AND account=$3 AND credential_version=$4),
                order_id=NULL,order_action=NULL,report_method=NULL,action_error=NULL,ig_stage=NULL,
                ig_http_status=NULL,ig_code=NULL,turn_delay=NULL,issued=$5 WHERE id=$1 RETURNING *""",
                                    job["id"], self.lease_seconds, account["id"], account["version"], issued)
            return dict(row, alias=account["alias"], external_id=account["external_id"], **dict(prefs))

    async def material(self, job, vault):
        row = await self.pool.fetchrow("""SELECT c.key_id,c.envelope FROM jobs j JOIN accounts a
            ON (j.owner,j.account,j.credential_version)=(a.owner,a.id,a.version) JOIN credentials c
            ON (c.owner,c.account,c.version)=(a.owner,a.id,a.version) JOIN auth_sessions s
            ON (s.owner,s.account,s.id,s.credential_version)=(j.owner,j.account,j.session_id,j.credential_version)
            WHERE j.id=$1 AND j.owner=$2 AND j.fence=$3 AND j.state IN ('validating','reporting')
            AND (a.state='active' OR (j.operation_type<>'auto_ig' AND a.state='validation_required'))
            AND s.status=a.state AND j.lease_until>now()""", job["id"], job["owner"], job["fence"])
        if not row:
            raise StaleLease()
        return vault.open(job["owner"], job["account"], job["credential_version"], row["key_id"], row["envelope"])

    async def heartbeat(self, job):
        result = await self.pool.execute("""UPDATE jobs SET lease_until=now()+make_interval(secs=>$4)
            WHERE id=$1 AND owner=$2 AND fence=$3 AND lease_until>now() AND state=ANY($5::text[])""",
                                         job["id"], job["owner"], job["fence"], self.lease_seconds, list(ACTIVE))
        return result == "UPDATE 1"

    async def advance(self, job, before, after, *, order=None, report=None, code=None, action=None,
                      evidence=None, pace=None):
        if (before, after) not in {("validating", "taking"), ("taking", "acting"), ("acting", "reporting")}:
            raise ValueError("invalid_transition")
        ig_stage, status, ig_code = evidence or (None, None, None)
        row = await self.pool.fetchrow("""UPDATE jobs SET state=$5,order_id=coalesce($6,order_id),report_method=$7,
            action_error=$8,order_action=coalesce($9,order_action),
            ig_stage=$10,ig_http_status=$11,ig_code=$12,turn_delay=coalesce($13,turn_delay),
            report_deadline=CASE WHEN $5='acting' THEN now()+interval '595 seconds' ELSE report_deadline END
            WHERE id=$1 AND owner=$2 AND fence=$3 AND state=$4 AND lease_until>now()
            AND (NOT stop_requested OR $4<>'validating') RETURNING state""",
                                       job["id"], job["owner"], job["fence"], before, after, order, report, code, action,
                                       ig_stage, status, ig_code, pace)
        if not row or row["state"] != after:
            raise StaleLease()

    async def defer_report(self, job, delay):
        result = await self.pool.execute("""UPDATE jobs SET state=CASE WHEN now()+make_interval(secs=>$4)
            <report_deadline THEN 'awaiting_report' ELSE 'uncertain' END, error_code='report_pending',
            due=now()+make_interval(secs=>$4),lease_until=NULL
            WHERE id=$1 AND owner=$2 AND fence=$3 AND state='reporting' AND lease_until>now()""",
                                         job["id"], job["owner"], job["fence"], delay)
        if result != "UPDATE 1":
            raise StaleLease()

    async def finish(self, job, before, *, success=False, code=None, delay=0, uncertain=False,
                     disable=False, cooldown=False, fatal=False, waiting=False, evidence=None):
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow("""UPDATE jobs SET state=CASE WHEN $5 THEN 'uncertain'
                WHEN stop_requested THEN 'cancelled' WHEN $11 OR
                ($9::text IS NOT NULL AND (operation_type<>'auto_ig' OR
                (NOT $12 AND consecutive_errors>=19))) THEN 'failed'
                WHEN target_count>0 AND completed+$6>=target_count THEN 'completed' ELSE 'queued' END,
                due=now()+make_interval(secs=>$7),completed=completed+$6,issued=issued+$6,
                skipped=skipped+$8,error_code=$9,next_action=$10,lease_until=NULL,
                consecutive_errors=CASE WHEN $12 THEN consecutive_errors
                    WHEN $9::text IS NULL THEN 0 ELSE consecutive_errors+1 END
                WHERE id=$1 AND owner=$2 AND fence=$3 AND state=$4 AND lease_until>now()
                RETURNING state,order_id,order_action""", job["id"], job["owner"], job["fence"], before, uncertain,
                                    int(success), job["delay_seconds"] if cooldown else max(delay, job["delay_seconds"]),
                                    int(bool(code) and before == "reporting"), code,
                                    "follow" if job["next_action"] == "like" else "like", fatal, waiting)
            if not row:
                raise StaleLease()
            if success and job["operation_type"] in {"validate_session","link_account"}:
                await db.execute("UPDATE accounts SET state='active' WHERE owner=$1 AND id=$2 AND version=$3",
                                 job["owner"], job["account"], job["credential_version"])
            if disable or cooldown:
                await db.execute("""UPDATE accounts SET state=CASE WHEN $4 THEN 'validation_required' ELSE state END,
                    available_at=now()+make_interval(secs=>$5) WHERE owner=$1 AND id=$2 AND version=$3""",
                                 job["owner"], job["account"], job["credential_version"], disable, max(delay, 5))
            stage, status, provider_code = evidence or (before, None, None)
            await db.execute("""INSERT INTO job_events(job,state,code,account_alias,order_id,action,
                provider_stage,http_status,provider_code) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                             job["id"], row["state"], code, job["alias"], row["order_id"], row["order_action"],
                             stage, status, provider_code)
            return row["state"]
