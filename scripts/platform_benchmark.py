"""Benchmark isolated command transactions and claims on a disposable PostgreSQL."""
import asyncio
import json
import os
import statistics
import time
from types import SimpleNamespace
from uuid import uuid4

import asyncpg

from app.commands import command
from app.database import Scheduler, migrate
from app.security import UserContext


async def main():
    dsn = os.environ["PLATFORM_TEST_DSN"]
    schema = "bench_" + uuid4().hex
    admin = await asyncpg.connect(dsn)
    await admin.execute(f"CREATE SCHEMA {schema}")
    pool = await asyncpg.create_pool(dsn, min_size=4, max_size=16, server_settings={"search_path": schema})
    try:
        async with pool.acquire() as db:
            await migrate(db)
        for users in (10, 50, 100, 500):
            cfg = SimpleNamespace(allowed=range(1, users+1), queued=users, admins=())
            await pool.execute("TRUNCATE tenants CASCADE")
            async def submit(uid):
                ctx = UserContext(1, uid, uid, 0, uid)
                start = time.perf_counter()
                reply = await command(pool, ctx, "/ig_run 1", cfg)
                if not reply.startswith("Đã xếp"):
                    raise RuntimeError("admission_failed")
                return (time.perf_counter()-start)*1000
            await pool.execute("INSERT INTO tenants(id) SELECT generate_series(1,$1::int)", users)
            await pool.execute("""INSERT INTO accounts(id,owner,platform,external_id,alias,version,state)
                SELECT gen_random_uuid(),id,'instagram',id::text,'fixture',1,'active' FROM tenants""")
            start = time.perf_counter()
            samples = sorted(await asyncio.gather(*(submit(u) for u in cfg.allowed)))
            elapsed = time.perf_counter()-start
            scheduling = {}
            for workers in (1, 4):
                scheduler = Scheduler(pool, capacity=workers)
                start = time.perf_counter()
                claimed = await asyncio.gather(*(scheduler.claim() for _ in range(workers)))
                scheduling[workers] = round((time.perf_counter()-start)*1000, 1)
                if len({r["owner"] for r in claimed if r}) != workers:
                    raise RuntimeError("incorrect_reservations")
                await pool.execute("UPDATE jobs SET state='queued',lease_until=NULL WHERE state='validating'")
            print(json.dumps(dict(users=users, requests_per_second=round(users/elapsed, 1),
                                  median_ms=round(statistics.median(samples), 1),
                                  p95_ms=round(samples[int(len(samples)*0.95)-1], 1), claim_batch_ms=scheduling)))
    finally:
        await pool.close()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


if __name__ == "__main__":
    asyncio.run(main())
