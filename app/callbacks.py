import hashlib
import secrets


async def issue(pool, ctx, action):
    if action != "/deleteaccount confirm":
        raise ValueError("unsupported_callback")
    token = secrets.token_urlsafe(24)
    digest = hashlib.sha256(token.encode()).digest()
    await pool.execute("""INSERT INTO callback_tokens VALUES($1,$2,$3,$4,$5,$6,now()+interval '3 minutes')
        ON CONFLICT(owner,bot,chat,thread) DO UPDATE SET digest=excluded.digest,command=excluded.command,
        expires=excluded.expires""", digest, ctx.user_id, ctx.bot_id, ctx.chat_id, ctx.thread_id, action)
    return token


async def consume(db, ctx, token):
    if len(token) != 32:
        return None
    return await db.fetchval("""DELETE FROM callback_tokens WHERE digest=$1 AND owner=$2 AND bot=$3
        AND chat=$4 AND thread=$5 AND expires>now() RETURNING command""", hashlib.sha256(token.encode()).digest(),
                             ctx.user_id, ctx.bot_id, ctx.chat_id, ctx.thread_id)
