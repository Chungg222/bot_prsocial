"""Run against a disposable PostgreSQL DB. Each test owns a new, randomly named schema."""
import asyncio
import base64
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from threading import Barrier
from uuid import uuid4

import asyncpg
from cryptography.exceptions import InvalidTag

from app.commands import command
from app.callbacks import consume, issue
from app.database import Scheduler, StaleLease, accounts, install_account, migrate, require_bot
from app.delivery import deliver_one
from app.security import UserContext, Vault, instagram_cookie
from app.maintenance import backup, import_backup, rotate
from app.polling import dispatch_batch
from app.instagram import InstagramAdapter, ProviderFailure
from app.worker import execute_turn
from prsocial import PRSocialAPIError


def vault():
    return Vault({"v1": base64.urlsafe_b64encode(os.urandom(32)).decode()}, "v1")


class Boundaries(unittest.TestCase):
    def test_mixed_mode_obeys_per_action_limits_without_claiming_order(self):
        adapter = InstagramAdapter.__new__(InstagramAdapter)
        adapter.name = "owner_ig"
        adapter.identity = Mock()
        adapter.pr = Mock()
        adapter.pr.confirm_instagram_accounts.return_value = {"required": True, "accounts": [
            {"username":"owner_ig","state":"confirmed"}]}
        row = {"username":"owner_ig", "follow":{"wait":900}, "like":{"wait":0}}
        adapter.pr.get_instagram_limits.return_value = {"accounts":[row]}
        adapter.pr.get_services.return_value = {"services":[
            {"platform":"instagram","action":action,"service_id":sid,"available":1}
            for sid,action in [(1,"follow"),(2,"like")]]}
        self.assertEqual(adapter.prepare("mixed","follow"),("like",2,15))
        with self.assertRaises(ProviderFailure) as caught:
            adapter.prepare("follow","follow")
        self.assertEqual(caught.exception.wait,900)
        row["username"] = "other"
        with self.assertRaisesRegex(ProviderFailure,"pr_limits_unavailable"):
            adapter.prepare("mixed","follow")
        adapter.pr.get_order.assert_not_called()

    def test_envelope_cannot_move_to_other_tenant_account_or_version(self):
        keys = vault()
        account = uuid4()
        kid, cipher = keys.seal(42, account, 1, {"cookie": "private-material"})
        self.assertNotIn(b"private-material", cipher)
        for scope in ((43, account, 1), (42, uuid4(), 1), (42, account, 2)):
            with self.assertRaises(InvalidTag):
                keys.open(*scope, kid, cipher)
        self.assertEqual(keys.open(42, account, 1, kid, cipher)["cookie"], "private-material")

    def test_private_context_and_import_domain(self):
        with self.assertRaises(ValueError):
            UserContext(1, 42, 43, 0, 1)
        text = "\n".join(f"#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\t{k}\t{v}" for k, v in
                         {"ds_user_id": "42", "sessionid": "session", "csrftoken": "token"}.items())
        self.assertEqual(instagram_cookie(text)[0], "42")
        for invalid in (text.replace(".instagram.com", "instagram.com.invalid"), text + "\nwrong", ""):
            with self.assertRaises(ValueError):
                instagram_cookie(invalid)


@unittest.skipUnless(os.getenv("PLATFORM_TEST_DSN"), "requires dedicated PostgreSQL")
class PlatformDB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = "suite_" + uuid4().hex
        self.dsn = os.environ["PLATFORM_TEST_DSN"]
        self.admin = await asyncpg.connect(self.dsn)
        await self.admin.execute(f"CREATE SCHEMA {self.schema}")
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=8,
                                              server_settings={"search_path": self.schema})
        self.addAsyncCleanup(self.cleanup)
        async with self.pool.acquire() as db:
            await migrate(db)
            await migrate(db)
        self.cfg = SimpleNamespace(allowed={11, 22, 33}, admins={33}, vault=vault(), queued=10, token="fixture")
        self.scheduler = Scheduler(self.pool, 2)

    async def cleanup(self):
        await self.pool.close()
        await self.admin.execute(f"DROP SCHEMA {self.schema} CASCADE")
        await self.admin.close()

    async def connect(self, owner, alias):
        await self.pool.execute("INSERT INTO tenants(id) VALUES($1) ON CONFLICT DO NOTHING", owner)
        async with self.pool.acquire() as db, db.transaction():
            return await install_account(db, self.cfg.vault, owner, alias, f"{owner}{alias}",
                                         {"pr_token": f"private-{owner}", "webkey":"fixture", "cookie": alias},
                                         verified=True)

    async def cmd(self, owner, update, text):
        return await command(self.pool, UserContext(1, owner, owner, 0, update), text, self.cfg)

    async def test_concurrent_claims_capacity_ownership_duplicate_update(self):
        for owner in self.cfg.allowed:
            await self.connect(owner, "first")
            replies = await asyncio.gather(*(self.cmd(owner, owner, "/ig_run 3") for _ in range(3)))
            self.assertEqual(len(set(replies)), 1)
        self.assertEqual(await self.pool.fetchval("SELECT count(*) FROM jobs"), 3)
        claimed = [j for j in await asyncio.gather(*(self.scheduler.claim() for _ in range(8))) if j]
        self.assertEqual(len(claimed), 2)
        self.assertNotEqual(claimed[0]["owner"], claimed[1]["owner"])
        for job in claimed:
            material = await self.scheduler.material(job, self.cfg.vault)
            self.assertEqual(material["pr_token"], f"private-{job['owner']}")
            with self.assertRaises(StaleLease):
                await self.scheduler.material(dict(job, owner=99), self.cfg.vault)
            with self.assertRaises(asyncpg.ForeignKeyViolationError):
                await self.pool.execute("UPDATE jobs SET account=$1 WHERE id=$2",
                                        next(j["account"] for j in claimed if j != job), job["id"])

    async def test_database_cannot_be_reassigned_to_another_bot(self):
        async with self.pool.acquire() as db:
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                await require_bot(db, 111)
            await migrate(db, bot_id=111)
            await migrate(db, bot_id=111)
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                await migrate(db, bot_id=222)
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                await require_bot(db, 222)
            await require_bot(db, 111)

    async def test_offline_migration_keeps_policy_for_accountless_and_blocked_users(self):
        from multiuser import UpdateQueue
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite"
            queue = UpdateQueue(path)
            try:
                queue.save_instagram_queue(11, {"mode": "follow", "quota": 3, "delay": 30})
                queue.set_order_log_display(11, True)
                queue.save_profile(22, "fixture-pr", "fixture-license")
                queue.save_instagram_accounts(22, [{"username": "private", "cookie": "ds_user_id=123"}])
                queue.set_blocked(22, True)
                queue.set_blocked(44, True)  # Outside the destination allowlist.
                queue.save_instagram_queue(33, {"assignment": {"id": 42}})
            finally:
                queue.db.close()
            async with self.pool.acquire() as pg:
                with self.assertRaisesRegex(ValueError, "reconcile_legacy_assignment"):
                    await import_backup(pg, self.cfg.vault, path, self.cfg.allowed)
                self.assertEqual(await pg.fetchval("SELECT count(*) FROM tenants"), 0)
                await import_backup(pg, self.cfg.vault, path, {11, 22})
                self.assertEqual(tuple(await pg.fetchrow(
                    "SELECT mode,quota,delay_seconds,show_logs FROM tenants WHERE id=11")), ("follow", 3, 30, True))
                self.assertTrue(await pg.fetchval("SELECT suspended FROM tenants WHERE id=22"))
                self.assertEqual(await pg.fetchval("SELECT count(*) FROM credentials"), 0)
                self.assertEqual(await pg.fetchval("SELECT count(*) FROM tenants"), 2)
                await self.cmd(11, 3, "/ig_error_log off")
                await self.cmd(33, 4, "/resume 22 confirm")
                await import_backup(pg, self.cfg.vault, path, {11, 22})
                self.assertFalse(await pg.fetchval("SELECT suspended FROM tenants WHERE id=22"))
                self.assertFalse(await pg.fetchval("SELECT show_logs FROM tenants WHERE id=11"))

    async def test_notification_preference_before_queueing_and_before_send(self):
        await self.connect(11, "first")
        await self.cmd(11, 1, "/ig_run 4")
        await self.cmd(11, 2, "/ig_error_log on")
        job = await self.scheduler.claim()
        await self.scheduler.finish(job, "validating", code="viewer_unavailable")
        await self.cmd(11, 3, "/ig_error_log off")
        await self.pool.execute("UPDATE jobs SET due=now() WHERE owner=11")
        job = await self.scheduler.claim()
        await self.scheduler.finish(job, "validating", code="provider_error", fatal=True)
        await self.cmd(11, 4, "/ig_error_log on")
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        self.assertTrue(await deliver_one(self.pool, bot))
        self.assertFalse(await deliver_one(self.pool, bot))
        self.assertNotIn("provider_error", bot.send_message.await_args.args[1])
        self.assertIn("provider_error", await self.cmd(11, 5, "/ig_error_log"))

    async def test_seven_private_chats_share_two_workers(self):
        # A and B finish; C needs reauthentication; D cancels; E needs manual
        # reconciliation; F is waiting for validation; G has no linked account.
        a, b, c, d, e, f, g = range(101, 108)
        self.cfg.allowed = {a, b, c, d, e, f, g}
        for owner in (a, b, c, d, e, f):
            await self.connect(owner, "account")
        await self.pool.execute("UPDATE accounts SET state='validation_required' WHERE owner=$1", f)
        await asyncio.gather(*(self.cmd(owner, owner, "/ig_run 1") for owner in self.cfg.allowed))
        await self.cmd(d, 201, "/ig_stop")

        calls = []
        def provider(job, material, _settings):
            owner = job["owner"]
            self.assertEqual(material["pr_token"], f"private-{owner}")
            adapter = Mock()
            adapter.prepare.return_value = ("like", 1, 15)
            adapter.take.return_value = {"id": 1000 + owner}
            adapter.act.return_value = ("check", None)
            if owner == c:
                adapter.prepare.side_effect = ProviderFailure("reauthentication_required", disable=True)
            if owner == e:
                adapter.act.side_effect = TimeoutError()
            calls.append((owner, adapter))
            return adapter

        for _ in range(5):
            claims = await asyncio.gather(*(self.scheduler.claim() for _ in range(3)))
            active = [job for job in claims if job]
            self.assertLessEqual(len(active), 2)
            if not active:
                break
            await asyncio.gather(*(execute_turn(self.scheduler, job, self.cfg, provider) for job in active))
            await self.pool.execute("UPDATE jobs SET due=now() WHERE state='queued'")
        jobs = {row["owner"]: row for row in await self.pool.fetch("SELECT owner,id,state FROM jobs")}
        self.assertEqual({owner: row["state"] for owner, row in jobs.items()},
                         {a: "completed", b: "completed", c: "failed", d: "cancelled", e: "uncertain"})
        self.assertEqual(sorted(owner for owner, adapter in calls if adapter.act.called), [a, b, e])
        self.assertEqual(sorted(owner for owner, adapter in calls if adapter.settle.called), [a, b])
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        for _ in range(len(jobs)):
            self.assertTrue(await deliver_one(self.pool, bot))
        self.assertFalse(await deliver_one(self.pool, bot))
        for sent in bot.send_message.await_args_list:
            owner, text = sent.args
            self.assertIn(str(jobs[owner]["id"]), text)
        for owner in self.cfg.allowed:
            history = await self.cmd(owner, owner + 200, "/history")
            for other_owner, job in jobs.items():
                self.assertEqual(str(job["id"]) in history, owner == other_owner)

    async def test_recover_before_action_quarantine_after_action_and_fence(self):
        await self.connect(11, "one")
        await self.cmd(11, 11, "/ig_run 1")
        old = await self.scheduler.claim()
        await self.pool.execute("UPDATE jobs SET lease_until=now()-interval '1 second'")
        fresh = await self.scheduler.claim()
        self.assertGreater(fresh["fence"], old["fence"])
        with self.assertRaises(StaleLease):
            await self.scheduler.advance(old, "validating", "taking")
        await self.scheduler.advance(fresh, "validating", "taking")
        await self.scheduler.advance(fresh, "taking", "acting", order=123)
        await self.pool.execute("UPDATE jobs SET lease_until=now()-interval '1 second'")
        self.assertIsNone(await self.scheduler.claim())
        self.assertEqual(await self.pool.fetchval("SELECT state FROM jobs"), "uncertain")
        await self.cmd(22, 12, f"/resolve {old['id']} confirm")
        self.assertEqual(await self.pool.fetchval("SELECT state FROM jobs"), "uncertain")
        await self.cmd(11, 13, f"/resolve {old['id']} confirm")
        self.assertEqual(await self.pool.fetchval("SELECT state FROM jobs"), "cancelled")

    async def test_same_order_for_same_account_is_not_executed_after_reconnect(self):
        await self.connect(11, "first")
        adapter = Mock()
        adapter.prepare.return_value = ("like", 22, 15)
        adapter.take.return_value = {"id": 12345}
        adapter.act.return_value = ("check", None)
        for seq in (1, 2):
            await self.cmd(11, seq, "/ig_run 1")
            await execute_turn(self.scheduler, await self.scheduler.claim(), self.cfg, lambda *_: adapter)
            if seq == 1:
                await self.connect(11, "first")  # Credential version changes; actor does not.
        adapter.act.assert_called_once()
        adapter.settle.assert_called_once()
        self.assertIn("#12345", await self.cmd(11, 3, "/status"))
        self.assertEqual(await self.pool.fetchval("SELECT error_code FROM jobs WHERE state='uncertain'"),
                         "order_already_reserved")

    async def test_stop_after_taking_prevents_action_and_preserves_assignment(self):
        await self.connect(11, "first")
        await self.cmd(11, 1, "/ig_run 1")
        job = await self.scheduler.claim()
        await self.scheduler.advance(job, "validating", "taking", action="like")
        await self.cmd(11, 2, "/ig_stop")
        with self.assertRaises(StaleLease):
            await self.scheduler.advance(job, "taking", "acting", order=123)
        self.assertEqual(tuple(await self.pool.fetchrow("SELECT state,order_id,error_code FROM jobs")),
                         ("uncertain", 123, "stopped_after_assignment"))

    async def test_report_recovery_rotation_cancellation_and_private_delivery(self):
        a = await self.connect(11, "first")
        await self.connect(11, "second")
        self.assertEqual(len(await accounts(self.pool, 11)), 2)
        self.assertEqual(await accounts(self.pool, 22), [])
        await self.cmd(11, 1, "/ig_run 2")
        seen, reports = [], []

        class Provider:
            def __init__(self, job, material, cfg):
                self.account = job["account"]
            def prepare(self, mode, action):
                return action, 1, 5
            def take(self, service):
                return {"id": 123}
            def act(self, action, order):
                seen.append(self.account)
                return "check", None
            def settle(self, method, order):
                reports.append(order)
                if len(reports) == 1:
                    raise PRSocialAPIError("flood", status_code=429, retry_after=5)
            def close(self):
                pass

        for expected in ("awaiting_report", "queued", "completed"):
            await execute_turn(self.scheduler, await self.scheduler.claim(), self.cfg, Provider)
            self.assertEqual(await self.pool.fetchval("SELECT state FROM jobs"), expected)
            await self.pool.execute("UPDATE jobs SET due=now()")
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(set(seen)), 2)
        self.assertIn(a, seen)
        self.assertEqual(len(reports), 3)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=991)))
        self.assertTrue(await deliver_one(self.pool, bot))
        self.assertEqual(bot.send_message.await_args.args[0], 11)
        self.assertFalse(await deliver_one(self.pool, bot))
        await self.cmd(11, 2, "/ig_run 3")
        await self.cmd(11, 3, "/ig_stop")
        self.assertIsNone(await self.scheduler.claim())

    async def test_callback_owner_chat_expiry_replay_and_deletion(self):
        await self.connect(11, "one")
        ctx = UserContext(1, 11, 11, 0, 9)
        old = await issue(self.pool, ctx, "/deleteaccount confirm")
        token = await issue(self.pool, ctx, "/deleteaccount confirm")
        self.assertIsNone(await consume(self.pool, ctx, old))
        self.assertIsNone(await consume(self.pool, UserContext(1,22,22,0,10), token))
        self.assertIsNone(await consume(self.pool, UserContext(2,11,11,0,11), token))
        self.assertEqual(await consume(self.pool, ctx, token), "/deleteaccount confirm")
        self.assertIsNone(await consume(self.pool, ctx, token))
        token = await issue(self.pool, ctx, "/deleteaccount confirm")
        await self.pool.execute("UPDATE callback_tokens SET expires=now()-interval '1 second'")
        self.assertIsNone(await consume(self.pool, ctx, token))
        await self.cmd(11,3,"/switch one")
        await self.cmd(11,4,"/deleteaccount confirm")
        for table in ("accounts","credentials","auth_sessions","tenants","callback_tokens"):
            self.assertEqual(await self.pool.fetchval(f"SELECT count(*) FROM {table}"), 0)

    async def test_rotation_replacement_isolation_and_key_rotation(self):
        account = await self.connect(11, "one")
        await self.connect(22, "two")
        new_key = vault()
        new_key.keys["v2"] = new_key.keys["v1"]
        new_key.keys["v1"] = self.cfg.vault.keys["v1"]
        new_key.current = "v2"
        async with self.pool.acquire() as db:
            self.assertEqual(await rotate(db,new_key), 2)
            self.assertEqual(await rotate(db,new_key), 0)
        await self.cmd(11,5,"/ig_run 1")
        job = await self.scheduler.claim()
        self.assertEqual((await self.scheduler.material(job,new_key))["cookie"], "one")
        with self.assertRaisesRegex(ValueError, "stop_run"):
            await self.connect(11,"one")
        await self.cmd(11,6,"/ig_stop")
        with self.assertRaises(StaleLease):
            await self.scheduler.material(job,new_key)
        self.assertEqual(await self.connect(11, "one"), account)
        self.assertEqual(await self.pool.fetchval("SELECT status FROM auth_sessions WHERE owner=11 AND credential_version=1"),"revoked")
        self.assertEqual(await self.pool.fetchval("SELECT status FROM auth_sessions WHERE owner=22"),"active")

    async def test_policy_during_run_and_uncertain_delivery(self):
        await self.connect(11,"one")
        await self.cmd(11,1,"/ig_run 1")
        await self.cmd(22,2,"/suspend 11 confirm")
        self.assertIsNotNone(await self.scheduler.claim())
        await self.cmd(33,3,"/suspend 11 confirm")
        self.assertIn("đình chỉ", await self.cmd(11,4,"/status"))
        self.assertIsNone(await self.scheduler.claim())
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError))
        await deliver_one(self.pool, bot)
        self.assertFalse(await deliver_one(self.pool, bot))
        self.assertEqual(await self.pool.fetchval("SELECT state FROM delivery_records"), "uncertain")
        self.assertEqual(await self.pool.fetchval("SELECT actor FROM admin_events"),33)

    async def test_read_only_legacy_backup_repeatable_and_never_auto_activated(self):
        with TemporaryDirectory() as tmp:
            source, dest = Path(tmp)/"legacy.sqlite", Path(tmp)/"backup.sqlite"
            db = sqlite3.connect(source)
            db.executescript("""CREATE TABLE profiles(user_id,api_token,webkey);
                INSERT INTO profiles VALUES(11,'fixture-pr','TEST-KEY');
                CREATE TABLE instagram_accounts(user_id,username,cookie,proxy);
                INSERT INTO instagram_accounts VALUES(11,'one','ds_user_id=987; sessionid=fixture','');""")
            db.close()
            original = source.read_bytes()
            backup(source,dest)
            with self.assertRaises(FileExistsError):
                backup(source,dest)
            async with self.pool.acquire() as pg:
                self.assertEqual(await import_backup(pg,self.cfg.vault,dest,{11}), 1)
                self.assertEqual(await import_backup(pg,self.cfg.vault,dest,{11}), 0)
            self.assertEqual(source.read_bytes(),original)
            self.assertEqual(await self.pool.fetchval("SELECT state FROM accounts"),"validation_required")
            self.assertNotIn(b"fixture-pr",await self.pool.fetchval("SELECT envelope FROM credentials"))
            self.assertIn("Chưa có",await self.cmd(11,8,"/ig_run 1"))
            await self.cmd(11,9,"/ig_check one")
            job = await self.scheduler.claim()
            self.assertEqual(job["operation_type"],"validate_session")

    async def test_a_already_rotating_when_b_joins_then_only_b_fails(self):
        await self.connect(11, "first")
        await self.connect(11, "second")
        await self.connect(22, "third")
        await self.cmd(11, 1, "/ig_run 3")
        seen = {11: [], 22: []}
        together = Barrier(2,timeout=5)
        class Provider:
            def __init__(self, job, material, cfg):
                self.owner = job["owner"]
                self.alias = job["alias"]
                if material["pr_token"] != f"private-{self.owner}" or material["cookie"] != self.alias:
                    raise ValueError("wrong_owner")
            def prepare(self, mode, preferred):
                return "follow", 1, 15
            def take(self, service):
                return {"id": 100 + len(seen[self.owner])}
            def act(self, action, order):
                seen[self.owner].append(self.alias)
                if self.owner == 22 or len(seen[11]) == 3:
                    together.wait()
                return ("ignore", "field_exception") if self.owner == 22 else ("check", None)
            def action_evidence(self):
                return "ig_action",200,"1675030"
            def settle(self,method,order_id):
                if method != ("ignore" if self.owner == 22 else "check"):
                    raise AssertionError("wrong_report")
            def close(self):
                pass
        for _ in range(2):
            await execute_turn(self.scheduler, await self.scheduler.claim(), self.cfg, Provider)
            await self.pool.execute("UPDATE jobs SET due=now() WHERE owner=11")
        self.assertEqual(set(seen[11]), {"first","second"})
        a = await self.scheduler.claim()
        await self.cmd(22, 2, "/ig_run 1")
        b = await self.scheduler.claim()
        self.assertEqual((a["owner"],b["owner"]),(11,22))
        await asyncio.gather(*(execute_turn(self.scheduler,j,self.cfg,Provider) for j in [a,b]))
        self.assertEqual(await self.pool.fetchval("SELECT completed FROM jobs WHERE owner=11 AND state='completed'"),3)
        self.assertIn("1675030",await self.cmd(22, 3, "/ig_error_log"))
        self.assertNotIn("1675030",await self.cmd(11, 4, "/ig_error_log"))
        self.assertEqual(await self.pool.fetchval("""SELECT count(*) FROM delivery_records d JOIN jobs j
            ON j.id=d.job WHERE j.owner=22"""),0)

    async def test_waits_do_not_stop_auto_and_new_import_needs_validation(self):
        aid = await self.connect(11,"first")
        await self.cmd(11, 1, "/ig_run 10")
        await self.pool.execute("UPDATE jobs SET consecutive_errors=19 WHERE owner=11")
        job = await self.scheduler.claim()
        await self.scheduler.finish(job, "validating", code="account_pacing", delay=86400, cooldown=True, waiting=True)
        self.assertEqual(await self.pool.fetchval("SELECT state FROM jobs WHERE owner=11"), "queued")
        self.assertGreater(await self.pool.fetchval("SELECT extract(epoch FROM available_at-now()) FROM accounts WHERE id=$1",aid),86390)
        await self.cmd(11, 2, "/ig_stop")
        async with self.pool.acquire() as db, db.transaction():
            await install_account(db,self.cfg.vault,11,"first","11first",{"pr_token":"private-11","cookie":"changed"})
        self.assertIn("Chưa có",await self.cmd(11,3,"/ig_run"))

    async def test_poll_retry_finishes_other_tenant_and_preserves_per_user_order(self):
        def update(seq, owner):
            return SimpleNamespace(update_id=seq,message=SimpleNamespace(from_user=SimpleNamespace(id=owner)))
        batch = [update(10,11), update(11,22), update(12,11)]
        visits = []
        async def dispatch(bot, u):
            visits.append(u.update_id)
            if u.update_id == 10 and visits.count(10) == 1:
                raise ConnectionError("simulated Redis outage")
        dispatcher = SimpleNamespace(feed_update=dispatch)
        bot = SimpleNamespace(id=100)
        with self.assertRaises(ConnectionError):
            await dispatch_batch(self.pool,bot,dispatcher,batch)
        self.assertIsNone(await self.pool.fetchval("SELECT next_update FROM polling_cursor"))
        self.assertEqual(await self.pool.fetchval("SELECT update_id FROM handled_updates"),11)
        await dispatch_batch(self.pool,bot,dispatcher,batch)
        self.assertEqual(visits.count(11),1)
        self.assertEqual(visits[-2:], [10,12])
        self.assertEqual(await self.pool.fetchval("SELECT next_update FROM polling_cursor"),13)

    async def test_explicit_link_only_then_validate_and_enable(self):
        await self.connect(11,"first")
        await self.pool.execute("UPDATE accounts SET state='validation_required'")
        await self.cmd(22,1,"/ig_link first confirm")
        self.assertIsNone(await self.scheduler.claim())
        await self.cmd(11,2,"/ig_link first confirm")
        missing = Mock()
        missing.link.side_effect = ProviderFailure("pr_verification_required",disable=True)
        await execute_turn(self.scheduler, await self.scheduler.claim(), self.cfg, lambda *_:missing)
        self.assertEqual(await self.pool.fetchval("SELECT state FROM accounts"),"validation_required")
        self.assertIn("pr_verification_required", await self.cmd(11,3,"/ig_error_log"))
        await self.cmd(11,4,"/ig_check first")
        ready = Mock()
        await execute_turn(self.scheduler, await self.scheduler.claim(), self.cfg, lambda *_:ready)
        ready.validate.assert_called_once()
        ready.act.assert_not_called()
        self.assertEqual(await self.pool.fetchval("SELECT state FROM accounts"),"active")
