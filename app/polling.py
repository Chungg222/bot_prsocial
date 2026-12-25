"""Acknowledge Telegram batches only after dispatch, with bounded per-chat ordering."""
import asyncio

from aiogram.exceptions import TelegramConflictError, TelegramRetryAfter, TelegramUnauthorizedError


async def dispatch_batch(pool, bot, dispatcher, updates, concurrency=16):
    if not updates:
        return
    completed = set(await pool.fetchval("""SELECT coalesce(array_agg(update_id),'{}'::bigint[])
        FROM handled_updates WHERE bot=$1 AND update_id=ANY($2::bigint[])""", bot.id, [u.update_id for u in updates]))
    conversations = {}
    for update in updates:
        if update.update_id in completed:
            continue
        event = update.message or update.callback_query
        sender = event.from_user if event else None
        conversations.setdefault(sender.id if sender else None, []).append(update)
    slots = asyncio.Semaphore(concurrency)

    async def dispatch_group(group):
        async with slots:
            for update in group:
                await dispatcher.feed_update(bot, update)
                await pool.execute("""INSERT INTO handled_updates(bot,update_id) VALUES($1,$2)
                    ON CONFLICT DO NOTHING""", bot.id, update.update_id)

    # Allow successful tenants to finish even if a different tenant fails.
    outcomes = await asyncio.gather(*(dispatch_group(group) for group in conversations.values()), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    await pool.execute("""INSERT INTO polling_cursor(bot,next_update) VALUES($1,$2) ON CONFLICT(bot)
        DO UPDATE SET next_update=excluded.next_update,advanced_at=now()""", bot.id, updates[-1].update_id + 1)


async def poll(pool, bot, dispatcher):
    backoff = 1
    while True:
        try:
            # Telegram can randomize its next ID after a week without updates.
            offset = await pool.fetchval("""SELECT next_update FROM polling_cursor WHERE bot=$1
                AND advanced_at>now()-interval '6 days'""", bot.id)
            updates = await bot.get_updates(offset=offset, limit=64, timeout=25,
                                            allowed_updates=["message","callback_query"], request_timeout=35)
            await dispatch_batch(pool, bot, dispatcher, updates)
            backoff = 1
        except (TelegramUnauthorizedError, TelegramConflictError):
            raise RuntimeError("polling_configuration_invalid") from None
        except TelegramRetryAfter as err:
            await asyncio.sleep(max(1, err.retry_after))
        except Exception:
            print('{"event":"gateway_batch_retry"}', flush=True)
            await asyncio.sleep(backoff)
            backoff = min(30, backoff*2)
