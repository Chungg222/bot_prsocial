import argparse
import asyncio
import os
import signal
import sys
from contextlib import suppress
from uuid import UUID, uuid4

import asyncpg
from aiogram import Bot

from .config import Settings
from .database import Scheduler, migrate, require_bot
from .delivery import deliver
from .gateway import serve
from .worker import execute_turn


async def supervise(scheduler, settings, stopped):
    replica = uuid4()
    while not stopped.is_set():
        await scheduler.pool.execute("""INSERT INTO worker_heartbeats(replica) VALUES($1)
            ON CONFLICT(replica) DO UPDATE SET seen_at=now()""", replica)
        job = await scheduler.claim()
        if not job:
            with suppress(TimeoutError):
                await asyncio.wait_for(stopped.wait(), 1)
            continue
        argv = [sys.executable, "-m", "app", "turn", str(job["owner"]), str(job["id"]), str(job["fence"])]
        proc = await asyncio.create_subprocess_exec(*argv)
        try:
            async with asyncio.timeout(600):
                while proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), 20)
                    except TimeoutError:
                        if not await scheduler.heartbeat(job):
                            break
                        await scheduler.pool.execute("UPDATE worker_heartbeats SET seen_at=now() WHERE replica=$1", replica)
        except TimeoutError:
            pass
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()


async def run(args):
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=5, command_timeout=15)
    try:
        if args.role == "migrate":
            async with pool.acquire() as db:
                await migrate(db, bot_id=int(os.environ["BOT_ID"]))
            return
        if args.role == "delivery":
            async with Bot(os.environ["BOT_TOKEN"]) as bot:
                await require_bot(pool, bot.id)
                await deliver(pool, bot)
            return
        settings = Settings.load(args.role)
        await require_bot(pool, int(settings.token.partition(":")[0]) if settings.token else int(os.environ["BOT_ID"]))
        scheduler = Scheduler(pool, settings.active)
        if args.role == "gateway":
            # A second polling process using this database/token cannot start.
            async with pool.acquire() as db:
                bot_id = int(settings.token.partition(":")[0])
                if not await db.fetchval("SELECT pg_try_advisory_lock($1)", -bot_id):
                    raise RuntimeError("poller_already_running")
                await serve(pool, settings)
        elif args.role == "turn":
            owner, job, fence = args.claim
            row = await pool.fetchrow("""SELECT j.*,a.alias,a.external_id,t.mode,t.delay_seconds,t.quota
                FROM jobs j JOIN accounts a ON (a.owner,a.id)=(j.owner,j.account)
                JOIN tenants t ON t.id=j.owner WHERE j.owner=$1 AND j.id=$2 AND j.fence=$3
                AND j.state IN ('validating','reporting') AND j.lease_until>now()""", int(owner), UUID(job), int(fence))
            if row:
                await execute_turn(scheduler, dict(row), settings)
        elif args.role == "worker":
            stop = asyncio.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                with suppress(NotImplementedError):
                    asyncio.get_running_loop().add_signal_handler(sig, stop.set)
            # Scale via replicas: one bounded subprocess per replica, global budget in PostgreSQL.
            await supervise(scheduler, settings, stop)
    finally:
        await pool.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("gateway", "worker", "delivery", "migrate", "turn"))
    parser.add_argument("claim", nargs="*")
    asyncio.run(run(parser.parse_args()))
