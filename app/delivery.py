import asyncio

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter


async def deliver_one(pool, bot):
    async with pool.acquire() as db, db.transaction():
        # After a crash, never repeat sendMessage if Telegram may already have accepted it.
        await db.execute("""UPDATE delivery_records SET state='uncertain'
            WHERE state='sending' AND due<now()""")
        row = await db.fetchrow("""WITH chosen AS (SELECT id FROM delivery_records WHERE state='pending'
            AND due<=now() ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE delivery_records d SET state='sending',due=now()+interval '120 seconds',attempts=d.attempts+1
            FROM chosen,jobs j,tenants t WHERE d.id=chosen.id AND j.id=d.job AND t.id=j.owner
            RETURNING d.*,j.owner,t.show_logs""")
    if not row:
        return False
    if not row["show_logs"] and row["event_state"] in ("queued", "awaiting_report"):
        await pool.execute("UPDATE delivery_records SET state='suppressed',code=NULL WHERE id=$1 AND state='sending'", row["id"])
        return True
    message_id = None
    wait = 0
    try:
        result = await bot.send_message(row["owner"], f"Auto IG {row['job']} · {row['event_state']}"
                                        + (f" · {row['code']}" if row["show_logs"] and row["code"] else ""))
        state, message_id = "delivered", result.message_id
    except TelegramRetryAfter as exc:
        state, wait = ("pending" if row["attempts"] < 6 else "failed"), max(exc.retry_after, 1)
    except TelegramForbiddenError:
        state = "failed"
    except Exception:
        state = "uncertain"
    await pool.execute("""UPDATE delivery_records SET state=$2,due=now()+make_interval(secs=>$3),
        telegram_message_id=$4 WHERE id=$1 AND state='sending'""", row["id"], state, wait, message_id)
    return True


async def deliver(pool, bot):
    while True:
        if not await deliver_one(pool, bot):
            await asyncio.sleep(1)
