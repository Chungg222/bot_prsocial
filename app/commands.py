"""Private command transaction: deduplicate before changing any durable state."""
import hashlib
import hmac
from uuid import UUID

from .database import accounts, live_job, submit
from .callbacks import consume

HELP = ("/accounts · /connect · /ig_link <tên> confirm · /ig_check <tên> · /switch <tên> · /disconnect <tên> confirm\n"
        "/ig_run [số đơn] · /ig_stop · /status · /history\n"
        "/settings <mixed|like|follow> <quota> <giây> · /ig_error_log on|off\n"
        "/resolve <mã phiên> confirm — đóng phiên chưa rõ kết quả sau khi đối soát")


def ticket(ctx, settings):
    return hmac.digest(settings.token.encode(), f"connect:{ctx.bot_id}:{ctx.user_id}:{ctx.update_id}".encode(),
                       "sha256").hex()


async def command(pool, ctx, text, settings, *, callback=None):
    if ctx.user_id not in settings.allowed:
        return "Hồ sơ chưa được cấp quyền."
    args = text.split()
    if not args or len(text) > 200 or not text.startswith("/"):
        return HELP
    name = args.pop(0).split("@")[0].lower()
    owner = ctx.user_id
    async with pool.acquire() as db, db.transaction():
        await db.execute("INSERT INTO tenants(id) VALUES ($1) ON CONFLICT DO NOTHING", owner)
        if await db.fetchval("SELECT suspended FROM tenants WHERE id=$1", owner):
            return "Hồ sơ đang bị đình chỉ."
        first = await db.fetchval("""INSERT INTO processed_updates(bot,update_id,owner) VALUES ($1,$2,$3)
            ON CONFLICT DO NOTHING RETURNING true""", ctx.bot_id, ctx.update_id, owner)
        if not first:
            return await db.fetchval("SELECT reply FROM processed_updates WHERE bot=$1 AND update_id=$2 AND owner=$3",
                                     ctx.bot_id, ctx.update_id, owner) or "Đã xử lý."
        if callback is not None:
            stored = await consume(db, ctx, callback)
            if stored is None:
                name, args = "/expired_callback", []
            else:
                name, *args = stored.split()
        if name == "/expired_callback":
            reply = "Nút đã hết hiệu lực."
        elif name in {"/suspend", "/resume"} and owner in settings.admins:
            if len(args) != 2 or not args[0].isdigit() or len(args[0]) > 16 or args[1] != "confirm":
                reply = "Dùng /suspend hoặc /resume <Telegram ID> confirm."
            else:
                target = int(args[0])
                if target in settings.admins or target not in settings.allowed:
                    reply = "Không có quyền."
                else:
                    suspend = name == "/suspend"
                    await db.execute("""INSERT INTO tenants(id,suspended) VALUES($1,$2)
                        ON CONFLICT(id) DO UPDATE SET suspended=excluded.suspended""", target, suspend)
                    if suspend:
                        await db.execute("""UPDATE jobs SET stop_requested=true,state=CASE WHEN state IN
                            ('validating','queued') THEN 'cancelled' ELSE state END WHERE owner=$1
                            AND state NOT IN ('uncertain','failed','completed','cancelled')""", target)
                    await db.execute("INSERT INTO admin_events(actor,target,action) VALUES($1,$2,$3)",owner,target,name)
                    reply = "Đã cập nhật quyền."
        elif name in {"/ig_run", "/ig_next"}:
            if len(args) > 1 or args and (not args[0].isascii() or not args[0].isdigit() or len(args[0]) > 5
                                          or int(args[0]) > 10000):
                reply = "Dùng /ig_run [0–10000]."
            else:
                target = 1 if name == "/ig_next" else int(args[0]) if args else 0
                reply = await submit(db, owner, target, settings.queued)
        elif name in {"/ig_check", "/ig_verify"} and len(args) == 1:
            reply = await submit(db, owner, 1, settings.queued, validate_alias=args[0].lstrip("@").lower())
        elif name == "/ig_link" and len(args) == 2 and args[1] == "confirm":
            reply = await submit(db, owner, 1, settings.queued, validate_alias=args[0].lstrip("@").lower(), link=True)
        elif name in {"/ig_stop", "/cancel"}:
            row = await db.fetchval("""UPDATE jobs SET stop_requested=true,
                state=CASE WHEN state IN ('queued','validating') THEN 'cancelled' ELSE state END
                WHERE owner=$1 AND state IN ('queued','validating','taking','acting','reporting','awaiting_report')
                RETURNING id""", owner)
            reply = "Đã yêu cầu dừng." if row else "Không có phiên để dừng."
        elif name in {"/status", "/ig_auto_status", "/tasks", "/history", "/queue"}:
            rows = await db.fetch("""SELECT id,state,completed,skipped,error_code,order_id,order_action FROM jobs WHERE owner=$1
                ORDER BY created_at DESC LIMIT 10""", owner)
            reply = "\n".join(f"{r['id']} · {r['state']} · xong {r['completed']} · bỏ {r['skipped']}"
                              + (f" · #{r['order_id']} {r['order_action'] or ''}".rstrip()
                                 if r['state'] == 'uncertain' and r['order_id'] else "")
                              + (f" · {r['error_code']}" if r['error_code'] else "") for r in rows) or "Chưa có phiên."
        elif name in {"/accounts", "/sessions", "/ig_accounts"}:
            rows = await accounts(db, owner)
            reply = "\n".join(f"@{r['alias']} · {r['platform']} · {r['state']} · v{r['version']}" for r in rows) or "Chưa kết nối."
        elif name == "/switch" and len(args) == 1:
            found = await db.fetchval("""UPDATE tenants t SET default_account=a.id FROM accounts a
                WHERE t.id=$1 AND a.owner=t.id AND a.alias=$2 AND a.state='active' RETURNING true""",
                                      owner, args[0].lstrip("@").lower())
            reply = "Đã chọn tài khoản bắt đầu cho phiên kế tiếp." if found else "Không có tài khoản sẵn sàng."
        elif name in {"/logout", "/deleteaccount"} and args == ["confirm"]:
            await db.fetchval("SELECT id FROM tenants WHERE id=$1 FOR UPDATE", owner)
            if await live_job(db, owner):
                reply = "Dừng hoặc đối soát phiên trước khi xóa."
            else:
                await db.execute("DELETE FROM tenants WHERE id=$1", owner)
                return "Đã xóa dữ liệu hồ sơ và credential khỏi bot."
        elif name == "/privacy":
            reply = "Kết quả chỉ gửi vào chat riêng. Credential được mã hóa. Dùng /deleteaccount để xóa hồ sơ."
        elif name == "/connect":
            await db.execute("""INSERT INTO connection_requests(digest,owner,expires)
                VALUES ($1,$2,now()+interval '5 minutes') ON CONFLICT(owner) DO UPDATE
                SET digest=excluded.digest,expires=excluded.expires""", hashlib.sha256(ticket(ctx, settings).encode()).digest(), owner)
            reply = "Mở cổng kết nối riêng trong 5 phút. Không gửi cookie hoặc khóa trong chat."
        elif name == "/settings":
            if (len(args) == 3 and args[0] in {"mixed", "follow", "like"} and
                    all(x.isascii() and x.isdigit() and len(x) <= 4 for x in args[1:]) and
                    1 <= int(args[1]) <= 100 and 5 <= int(args[2]) <= 3600):
                await db.execute("UPDATE tenants SET mode=$2,quota=$3,delay_seconds=$4 WHERE id=$1",
                                 owner, args[0], int(args[1]), int(args[2]))
            r = await db.fetchrow("SELECT mode,quota,delay_seconds FROM tenants WHERE id=$1", owner)
            reply = f"{r['mode']} · {r['quota']} đơn/lượt · {r['delay_seconds']}s. /settings <mode> <quota> <giây>"
        elif name == "/ig_error_log":
            if args in (["on"], ["off"]):
                await db.execute("UPDATE tenants SET show_logs=$2 WHERE id=$1", owner, args == ["on"])
                reply = "Đã cập nhật thông báo lỗi."
            else:
                rows = await db.fetch("""SELECT e.* FROM job_events e JOIN jobs j ON j.id=e.job
                    WHERE j.owner=$1 AND e.code IS NOT NULL ORDER BY e.id DESC LIMIT 10""", owner)
                lines = []
                for event in rows:
                    fields = [f"{event['at']:%H:%M:%S} UTC", event["code"]]
                    if event["account_alias"]:
                        fields.append("@" + event["account_alias"])
                    if event["order_id"]:
                        fields.append(f"#{event['order_id']} {event['action'] or ''}".strip())
                    if event["provider_stage"]:
                        fields.append(event["provider_stage"])
                    if event["http_status"]:
                        fields.append(f"HTTP {event['http_status']}")
                    if event["provider_code"] and event["provider_code"] != event["code"]:
                        fields.append(event["provider_code"])
                    lines.append(" · ".join(fields))
                reply = "\n".join(lines) or "Chưa có lỗi."
        elif name == "/disconnect" and len(args) == 2 and args[1] == "confirm":
            await db.fetchval("SELECT id FROM tenants WHERE id=$1 FOR UPDATE", owner)
            if await live_job(db, owner):
                reply = "Dừng hoặc đối soát phiên đang chạy trước khi gỡ."
            else:
                aid = await db.fetchval("UPDATE accounts SET state='revoked' WHERE owner=$1 AND alias=$2 RETURNING id",
                                        owner, args[0].lower().lstrip("@"))
                if aid:
                    await db.execute("DELETE FROM credentials WHERE owner=$1 AND account=$2", owner, aid)
                reply = "Đã gỡ phiên." if aid else "Không tìm thấy tài khoản."
        elif name == "/resolve" and len(args) == 2 and args[1] == "confirm":
            try:
                job = UUID(args[0])
            except ValueError:
                reply = "Mã phiên không hợp lệ."
            else:
                closed = await db.fetchval("""UPDATE jobs SET state='cancelled',error_code='closed_by_owner'
                    WHERE owner=$1 AND id=$2 AND state='uncertain' RETURNING id""", owner, job)
                reply = "Đã đóng phiên; không chạy lại thao tác." if closed else "Không có phiên cần đối soát."
        else:
            reply = HELP
        await db.execute("UPDATE processed_updates SET reply=$3 WHERE bot=$1 AND update_id=$2",
                         ctx.bot_id, ctx.update_id, reply)
        return reply
