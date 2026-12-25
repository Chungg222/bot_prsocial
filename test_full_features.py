"""Bổ sung kiểm thử Follow IG, chế độ Hỗn hợp, Proxy và menu tinh gọn."""

import json
import threading
import time
import urllib.parse
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import InstagramWorkerManager, onboard_instagram_account, take_and_execute_ig_order
from multiuser import UpdateQueue
from prsocial import PRSocialAPIError, PRSocialClient
from telegram_bot import process_users, reply_to, user_menu
from webkey import UNAVAILABLE


def private_update(update_id, user_id, text):
    return {
        "update_id": update_id,
        "message": {"chat": {"type": "private", "id": user_id},
                    "from": {"id": user_id}, "text": text},
    }


class FollowEngineTest(unittest.TestCase):
    def test_follow_target_real_graphql_flow_against_local_emulator(self):
        calls = []

        class IGHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(("GET", self.path))
                html = (
                    '["DTSGInitialData",[],{"token":"dtsg_live"}]'
                    '["LSD",[],{"token":"lsd_live"}]'
                    '"actorID":"999""profile_id":"987654321"'
                )
                data = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                calls.append(("POST", self.path, body))
                resp = {"data": {"xdt_create_friendship": {
                    "username": "target_user", "friendship_status": {"following": True}
                }}}
                data = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), IGHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with patch("ig_engine.IG_BASE", base):
                ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
                res = ig.follow_target("https://www.instagram.com/target_user/")
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(res["action"], "follow")
                self.assertEqual(res["target"], "target_user")
                posts = [c for c in calls if c[0] == "POST"]
                self.assertEqual(len(posts), 1)
                self.assertIn('"target_user_id":"987654321"', urllib.parse.unquote(posts[0][2]))
                self.assertIn("usePolarisFollowMutation", posts[0][2])
                ig.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_follow_target_handles_not_found_and_rate_limit(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        ig.session = Mock()
        ig.session.get.return_value = Mock(status_code=404, text="Not Found", url="https://www.instagram.com/ghost/")
        res = ig.follow_target("https://www.instagram.com/ghost/")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("not_found"))

        ig.session.get.return_value = Mock(
            status_code=200, url="https://www.instagram.com/target/",
            text='["DTSGInitialData",[],{"token":"d"}]"actorID":"999""profile_id":"123"',
        )
        ig.session.post.return_value = Mock(status_code=429, text="")
        res2 = ig.follow_target("https://www.instagram.com/target/")
        self.assertFalse(res2["ok"])
        self.assertTrue(res2.get("rate_limited"))
        ig.close()


class MixedModeAndProxyTest(unittest.TestCase):
    def test_replacing_cookie_while_verifying_order_or_post(self):
        for verification in ("none", "waiting"):
            with self.subTest(verification=verification), TemporaryDirectory() as directory:
                inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
                try:
                    def upload(cookie):
                        inbox.save_instagram_accounts(42, [{"username": "alpha", "cookie": cookie}], enroll=["alpha"])

                    upload("sessionid=old")
                    pr = Mock(spec=PRSocialClient)
                    pr.confirm_instagram_accounts.return_value = {"accounts": [{
                        "state": verification, "post_url": "https://www.instagram.com/p/fixture/",
                    }]}
                    pr.get_services.return_value = {"services": [{
                        "platform": "instagram", "action": "like", "service_id": 1, "available": 1,
                    }]}
                    def take(*_):
                        upload("sessionid=new")
                        return {"response": {"id": 1, "url": "https://www.instagram.com/p/fixture/"}}

                    def reject_old(*_):
                        upload("sessionid=new")
                        return {"ok": False, "auth_expired": True, "error": "old session"}

                    pr.get_order.side_effect = take
                    pr.check_order.return_value = {"ok": True}
                    def factory(cookie, proxy):
                        ig = Mock(spec=InstagramWebClient)
                        ig.cookie = cookie
                        ig.execute_action.return_value = {"ok": True}
                        ig.like_post.side_effect = reject_old
                        return ig

                    result = onboard_instagram_account(pr, inbox, 42, "alpha", ig_client_factory=factory)
                    account = inbox.get_instagram_account(42, "alpha")
                    self.assertEqual((account["cookie"], account["status"]), ("sessionid=new", "ok"))
                    expected = "pending" if verification == "waiting" else "checking"
                    self.assertEqual(result["state"], expected)
                    self.assertEqual(inbox.instagram_onboarding(42)["alpha"][0], expected)
                finally:
                    inbox.close()

    def test_delay_keeps_rotation_committed_after_command_started(self):
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                get = inbox.instagram_queue
                state = dict(get(42), accounts=["a", "b"])
                inbox.save_instagram_queue(42, state)
                def read_before_rotation(uid):
                    snapshot = get(uid)
                    if snapshot["accounts"][0] == "a":
                        inbox.save_instagram_queue(uid, dict(snapshot, accounts=["b", "a"], next_action="follow"))
                    return snapshot

                with patch.object(inbox, "instagram_queue", side_effect=read_before_rotation):
                    reply_to(private_update(1, 42, "/ig_delay 30")["message"], 42, Mock(), inbox=inbox)
                self.assertEqual((get(42)["delay"], get(42)["accounts"], get(42)["next_action"]),
                                 (30, ["b", "a"], "follow"))
            finally:
                inbox.close()

    def test_manual_pickup_cannot_overlap_auto_or_a_held_assignment(self):
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                pr = Mock(spec=PRSocialClient)
                manager = Mock(spec=InstagramWorkerManager)
                msg = private_update(1, 42, "/take 1 @alpha")["message"]
                manager.is_running.return_value = True
                reply_to(msg, 42, pr, inbox=inbox, worker_manager=manager)
                pr.get_order.assert_not_called()
                manager.is_running.return_value = False
                pr.get_order.return_value = {"response": {"id": 1, "url": "https://www.instagram.com/p/fixture/"}}
                reply_to(msg, 42, pr, inbox=inbox, worker_manager=manager)
                self.assertEqual(inbox.instagram_queue(42)["assignment"]["account"], "alpha")
                reply_to(msg, 42, pr, inbox=inbox, worker_manager=manager)
                pr.get_order.assert_called_once()
                self.assertIn("thủ công", InstagramWorkerManager().start(42, pr, None, inbox, lambda _: None))
            finally:
                inbox.close()

    def test_mixed_mode_alternates_like_and_follow_and_uses_account_proxy(self):
        proxy = "https://user:p%40ss@1.2.3.4:7131"
        client = Mock(spec=PRSocialClient)
        client.get_instagram_limits.return_value = {"accounts": [{"username": "acc_mix", "like": {"wait": 0}, "follow": {"wait": 0}}]}
        client.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 10, "delay": 1},
            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 10, "delay": 1},
        ]}
        client.get_order.side_effect = [
            {"response": {"id": 11, "url": "https://www.instagram.com/p/P1/", "action": "like", "retry_after": 1}},
            {"response": {"id": 12, "url": "https://www.instagram.com/u1/", "action": "follow", "retry_after": 1}},
            {"response": {"id": 13, "url": "https://www.instagram.com/p/P2/", "action": "like", "retry_after": 1}},
            {"response": {"id": 14, "url": "https://www.instagram.com/u2/", "action": "follow", "retry_after": 1}},
        ]
        client.check_order.return_value = {"ok": True, "status": "on_check", "reward": 0.002}

        executed = []

        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"

        def exec_action(action, url):
            executed.append((action, url))
            return {"ok": True, "action": action}

        fake_ig.execute_action.side_effect = exec_action

        done = Event()
        notifications = []

        def notify(text):
            notifications.append(text)
            if "Kết thúc Auto IG" in text:
                done.set()

        manager = InstagramWorkerManager()
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "acc_mix", "cookie": "sessionid=s1; csrftoken=c1", "proxy": proxy}])
                state = inbox.instagram_queue(42)
                state["accounts"] = ["acc_mix"]
                state["mode"] = "mixed"
                state["delay"] = 1
                inbox.save_instagram_queue(42, state)

                with patch("ig_worker._make_ig_client", return_value=fake_ig) as make_mock:
                    reply_to(
                        private_update(1, 42, "/ig_run 4")["message"], 42, client,
                        inbox=inbox, worker_manager=manager, notify=notify,
                        ig_client_factory=lambda **kw: fake_ig,
                    )
                    self.assertTrue(done.wait(8))

                self.assertEqual([x[0] for x in executed], ["like", "follow", "like", "follow"])
                self.assertEqual(client.check_order.call_count, 4)
                self.assertTrue(any("Đã xử lý: 4 đơn" in m for m in notifications), notifications)
                self.assertIn(proxy, str(make_mock.call_args_list))
            finally:
                manager.stop_all()
                inbox.close()

    def test_concurrent_telegram_runs_rotate_in_batches_and_wait_across_switches(self):
        manager = InstagramWorkerManager()
        overlap = Barrier(2, timeout=3)
        configs = {42: (100, 10, 10), 43: (14, 3, 12)}
        pickups = {uid: [] for uid in configs}
        delays = {uid: [] for uid in configs}
        done = {uid: Event() for uid in configs}

        def pickup(uid, service_id, account):
            if not pickups[uid]:
                overlap.wait()
            pickups[uid].append((account, service_id))
            return {"response": {"id": len(pickups[uid]), "url": "https://www.instagram.com/p/test/", "retry_after": 1}}

        def factory(cookie, proxy):
            ig = Mock(spec=InstagramWebClient)
            ig.cookie = cookie
            ig.execute_action.return_value = {"ok": True}
            return ig

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                with patch("ig_worker._WorkerSession.wait_between_orders", lambda run, sec: delays[run.user_id].append(sec)):
                    for uid, (total, quota, delay) in configs.items():
                        client = Mock(spec=PRSocialClient)
                        client.get_instagram_limits.return_value = {"accounts": []}
                        client.get_services.return_value = {"services": [
                            {"platform": "instagram", "action": action, "service_id": sid, "available": 100}
                            for action, sid in (("like", 1), ("follow", 2))
                        ]}
                        client.get_order.side_effect = lambda sid, acc, uid=uid: pickup(uid, sid, acc)
                        client.check_order.return_value = {"ok": True, "status": "on_check"}
                        accounts = [f"ig_{uid}_a", f"ig_{uid}_b"]
                        inbox.save_instagram_accounts(uid, [
                            {"username": name, "cookie": f"sessionid={name}"} for name in accounts
                        ])
                        state = inbox.instagram_queue(uid)
                        state.update(accounts=accounts, issued=quota - 1, mode="mixed", quota=quota, delay=delay)
                        inbox.save_instagram_queue(uid, state)

                        def notify(text, uid=uid):
                            if "Kết thúc Auto IG" in text:
                                done[uid].set()

                        reply_to(private_update(1, uid, f"/ig_run {total}")["message"], uid, client, inbox=inbox,
                                 worker_manager=manager, notify=notify, ig_client_factory=factory)
                    for uid, (total, quota, delay) in configs.items():
                        self.assertTrue(done[uid].wait(8))
                        expected = [
                            (f"ig_{uid}_{'ab'[(i // quota) % 2]}", 1 + i % 2) for i in range(total)
                        ]
                        self.assertEqual(pickups[uid], expected)
                        self.assertEqual(delays[uid], [delay] * (total - 1))
            finally:
                manager.stop_all()
                inbox.close()

    def test_follow_field_exception_only_cools_the_failed_action_in_its_own_run(self):
        manager = InstagramWorkerManager()
        overlap = Barrier(2, timeout=4)
        clients, sessions, finished = {}, {}, {}

        def follow_response(uid):
            overlap.wait()
            payload = ({"errors": [{"message": "A server error field_exception occurred."}]} if uid == 42 else
                       {"data": {"xdt_create_friendship": {"friendship_status": {"following": True}}}})
            return Mock(status_code=200, text=json.dumps(payload), cookies={}, headers={})

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                with patch("ig_worker._WorkerSession.wait_between_orders"):
                    for uid in (42, 43):
                        name = f"ig_{uid}"
                        cookie = f"sessionid=fixture_{uid}; ds_user_id={uid}"
                        inbox.save_instagram_accounts(uid, [{"username": name, "cookie": cookie}])
                        state = inbox.instagram_queue(uid)
                        state.update(accounts=[name], mode="mixed", next_action="follow")
                        inbox.save_instagram_queue(uid, state)
                        client = clients[uid] = Mock(spec=PRSocialClient)
                        client.get_instagram_limits.return_value = {"accounts": []}
                        client.get_services.return_value = {"services": [
                            {"platform": "instagram", "action": act, "service_id": sid, "available": 2}
                            for sid, act in [(1, "follow"), (2, "like")]
                        ]}
                        client.get_order.side_effect = [
                            {"response": {"id": 1, "url": "https://www.instagram.com/target/"}},
                            {"response": {"id": 2, "url": "https://www.instagram.com/p/fixture/"}},
                        ]
                        client.check_order.return_value = {"ok": True}
                        client.ignore_order.return_value = {"ok": True}
                        ig = InstagramWebClient(cookie=cookie)
                        ig.close()
                        sessions[uid] = ig.session = Mock()
                        ig.session.get.return_value = Mock(status_code=200, cookies={}, headers={}, text=(
                            '["DTSGInitialData",[],{"token":"fixture"}]"profile_id":"123"'
                            f'"actorID":"{uid}"'
                        ))
                        ig.session.post.side_effect = lambda *a, uid=uid, **kw: follow_response(uid)
                        ig.like_post = Mock(return_value={"ok": True})
                        finished[uid] = Event()
                        def notify(text, uid=uid):
                            if "Kết thúc Auto IG" in text:
                                finished[uid].set()
                        manager.start(uid, client, None, inbox, notify, max_orders=1, max_consec_fail=1,
                                      ig_client_factory=lambda ig=ig, **kw: ig)
                    for event in finished.values():
                        self.assertTrue(event.wait(6))
                clients[42].ignore_order.assert_called_once_with(1, "ig_42")
                clients[42].check_order.assert_called_once_with(2, "ig_42")
                self.assertEqual([c.args for c in clients[42].get_order.call_args_list], [(1, "ig_42"), (2, "ig_42")])
                clients[43].check_order.assert_called_once_with(1, "ig_43")
                clients[43].ignore_order.assert_not_called()
                for uid in clients:
                    self.assertEqual(sessions[uid].post.call_count, 1)
                    self.assertEqual(inbox.get_instagram_account(uid, f"ig_{uid}")["status"], "ok")
            finally:
                manager.stop_all()
                inbox.close()

    def test_late_second_run_both_hit_repeated_errors_and_resume_after_cooldown(self):
        manager = InstagramWorkerManager()
        accounts = {42: ["first_a", "first_b"], 43: ["second"]}
        ready_for_second, recover = Event(), Event()
        waiting = {uid: Event() for uid in accounts}
        finished = {uid: Event() for uid in accounts}
        start_overlap = Barrier(3, timeout=5)
        clients, actions = {}, {uid: [] for uid in accounts}
        clock = Mock(wraps=time)
        clock.time.return_value = time.time()

        def execute(uid, name):
            actions[uid].append(name)
            if uid == 42 and len(actions[uid]) <= 2:
                return {"ok": True}
            if len(actions[uid]) == (3 if uid == 42 else 1):
                ready_for_second.set()
                start_overlap.wait()
            if recover.is_set():
                return {"ok": True}
            return {"ok": False, "error": "Phản hồi Follow IG không phải JSON hợp lệ."}

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                with patch("ig_worker.time", clock), patch("ig_worker._WorkerSession.wait_between_orders"):
                    for uid, names in accounts.items():
                        if uid == 43:
                            self.assertTrue(ready_for_second.wait(5))
                            self.assertEqual(actions[42][:2], accounts[42])
                        pr = clients[uid] = Mock(spec=PRSocialClient)
                        pr.get_instagram_limits.return_value = {}
                        pr.get_services.return_value = {"services": [
                            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 20}
                        ]}
                        def take(sid, name, uid=uid):
                            return {"response": {"id": len(actions[uid]) + 1, "url": "https://www.instagram.com/target/"}}
                        pr.get_order.side_effect = take
                        pr.check_order.return_value = pr.ignore_order.return_value = {"ok": True}
                        inbox.save_instagram_accounts(uid, [{"username": n, "cookie": f"sessionid={n}"} for n in names])
                        def factory(cookie, proxy, uid=uid):
                            ig = Mock(spec=InstagramWebClient)
                            ig.cookie = cookie
                            ig.execute_action.side_effect = lambda *_: execute(uid, cookie.split("=")[1])
                            return ig
                        def notify(text, uid=uid):
                            if "Kết thúc Auto IG" in text:
                                finished[uid].set()
                        manager.start(uid, pr, None, inbox, notify, max_orders=3 if uid == 42 else 1,
                                      ig_client_factory=factory)
                        def wait_for_clock(seconds, uid=uid):
                            waiting[uid].set()
                            return recover.wait(5)
                        manager._workers[uid].stop_event.wait = wait_for_clock
                    start_overlap.wait()
                    for uid in accounts:
                        self.assertTrue(waiting[uid].wait(5))
                        self.assertTrue(manager.is_running(uid))
                        self.assertIn("Thử lại @", manager.status_text(uid))
                        self.assertEqual(clients[uid].ignore_order.call_count, 3 * len(accounts[uid]))
                    clock.time.return_value += 901
                    recover.set()
                    for uid in accounts:
                        self.assertTrue(finished[uid].wait(5))
                        self.assertEqual(clients[uid].check_order.call_count, 3 if uid == 42 else 1)
            finally:
                recover.set()
                manager.stop_all()
                inbox.close()

    def test_transient_webkey_failure_holds_work_until_verified(self):
        manager = InstagramWorkerManager()
        denied = Event()
        finished = Event()
        gate = Mock()
        gate.next_check = 0
        def denial():
            if denied.is_set():
                return None
            denied.set()
            return UNAVAILABLE
        gate.denial.side_effect = denial
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "ig", "cookie": "sessionid=fixture"}])
                pr = Mock(spec=PRSocialClient)
                pr.get_services.return_value = {"services": [
                    {"platform": "instagram", "action": "like", "service_id": 1, "available": 1}
                ]}
                pr.get_order.return_value = {"response": {"id": 1, "url": "https://www.instagram.com/p/test/"}}
                pr.check_order.return_value = {"ok": True}
                ig = Mock(cookie="sessionid=fixture")
                ig.execute_action.return_value = {"ok": True}
                manager.start(42, pr, gate, inbox, lambda _: finished.set(), max_orders=1, ig_client_factory=lambda **_: ig)
                self.assertTrue(denied.wait(3))
                pr.get_order.assert_not_called()
                self.assertTrue(finished.wait(4))
                self.assertEqual(gate.denial.call_count, 2)
                pr.check_order.assert_called_once_with(1, "ig")
            finally:
                manager.stop_all()
                inbox.close()

    def test_two_workers_isolate_same_order_id_and_resume_failed_report_after_restart(self):
        clients, instagram, done, notices = {}, {}, {}, {}
        both_running = Barrier(2, timeout=3)

        def execute_in_parallel(*_):
            both_running.wait()
            return {"ok": True}

        for uid in (42, 43):
            client = clients[uid] = Mock(spec=PRSocialClient)
            client.get_instagram_limits.return_value = {"accounts": []}
            client.get_services.return_value = {"services": [
                {"platform": "instagram", "action": "like", "service_id": 2, "available": 1},
            ]}
            client.get_order.return_value = {"response": {
                "id": 11, "url": "https://www.instagram.com/p/TestPost/", "action": "like",
            }}
            client.check_order.return_value = {"ok": True, "status": "on_check"}
            ig = instagram[uid] = Mock(spec=InstagramWebClient)
            ig.cookie = f"sessionid=session-{uid}; ds_user_id={uid}"
            ig.execute_action.side_effect = execute_in_parallel
            done[uid], notices[uid] = Event(), []
        clients[42].check_order.side_effect = [
            PRSocialAPIError("flood", status_code=429, retry_after=20),
            {"ok": True, "status": "on_check"},
        ]

        manager = InstagramWorkerManager()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            try:
                for uid in clients:
                    account = f"ig_{uid}"
                    inbox.save_instagram_accounts(uid, [{"username": account, "cookie": instagram[uid].cookie}])

                    def notify(text, user_id=uid):
                        notices[user_id].append(text)
                        if "Kết thúc Auto IG" in text:
                            done[user_id].set()

                    manager.start(
                        uid, clients[uid], None, inbox, notify, max_orders=1,
                        ig_client_factory=lambda user_id=uid, **_: instagram[user_id],
                    )
                self.assertTrue(all(event.wait(5) for event in done.values()), notices)
                self.assertIn("Đã chuyển sang gửi lại kết quả: 1 đơn", notices[42][-1])
                self.assertIn("Đã xử lý: 1 đơn", notices[43][-1])
                self.assertEqual(inbox.pending_instagram_reports(42), {"ig_42"})
                self.assertEqual(inbox.pending_instagram_reports(43), set())
            finally:
                manager.stop_all()
                inbox.close()

            inbox = UpdateQueue(path)
            try:
                inbox.finish_instagram_report(42, "ig_42", 11, 0)
                users = {uid: (client, None) for uid, client in clients.items()}
                with patch("telegram_bot.send_reply", side_effect=lambda *_: inbox.stop()) as send:
                    with ThreadPoolExecutor(1) as workers:
                        job = workers.submit(process_users, inbox, "123:test", users)
                        try:
                            job.result(timeout=3)
                        finally:
                            inbox.stop()
                self.assertIn("đã gửi lại thành công", send.call_args.args[3])
                self.assertEqual(send.call_args.args[2]["chat"]["id"], 42)
                self.assertEqual([call.args for call in clients[42].check_order.call_args_list], [(11, "ig_42")] * 2)
                clients[43].check_order.assert_called_once_with(11, "ig_43")
                self.assertEqual(inbox.pending_instagram_reports(42), set())
                for uid in clients:
                    instagram[uid].execute_action.assert_called_once()
                    clients[uid].ignore_order.assert_not_called()
            finally:
                inbox.close()

    def test_duplicate_instagram_identity_is_not_taken_twice_and_cookie_refresh_is_conditional(self):
        client = Mock(spec=PRSocialClient)
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "first", "cookie": "sessionid=old; ds_user_id=900"}])
                inbox.save_instagram_accounts(43, [{"username": "other_name", "cookie": "sessionid=other; ds_user_id=900"}])
                old = inbox.get_instagram_account(42, "first")
                with inbox.instagram_job(42, "first") as claimed:
                    self.assertTrue(claimed)
                    self.assertEqual(take_and_execute_ig_order(client, inbox, 42, "second", 2, "like"), (None, None))
                    self.assertEqual(take_and_execute_ig_order(client, inbox, 43, "other_name", 2, "like"), (None, None))
                client.get_order.assert_not_called()
                inbox.save_instagram_accounts(42, [{"username": "first", "cookie": "sessionid=new; ds_user_id=900"}])
                self.assertFalse(inbox.update_instagram_session(42, old, "sessionid=expired", "auth_expired"))
                self.assertEqual(inbox.get_instagram_account(42, "first")["cookie"], "sessionid=new; ds_user_id=900")
                self.assertEqual(inbox.get_instagram_account(42, "first")["status"], "ok")
            finally:
                inbox.close()

    def test_prsocial_http_429_shares_ip_backoff_without_blocking_reports(self):
        base = "https://pr-fixture.test"
        a = PRSocialClient("prsa_a", base_url=base)
        b = PRSocialClient("prsa_b", base_url=base)
        self.addCleanup(a.session.close)
        self.addCleanup(b.session.close)
        limited = Mock(status_code=429, headers={"Retry-After": "20"})
        limited.json.side_effect = ValueError
        approved = Mock(status_code=200, headers={}, json=lambda: {"ok": True})
        with patch.object(PRSocialClient, "_ip_backoff", {}), \
             patch.object(a.session, "request", return_value=limited), \
             patch.object(b.session, "request", return_value=approved) as request:
            with self.assertRaises(PRSocialAPIError) as initial:
                a.get_order(2, "ig_a")
            self.assertEqual(initial.exception.retry_after, 20)
            with self.assertRaises(PRSocialAPIError) as blocked:
                b.get_order(2, "ig_b")
            self.assertEqual(blocked.exception.status_code, 429)
            request.assert_not_called()
            self.assertTrue(b.check_order(11, "ig_b")["ok"])

    def test_paged_list_tolerates_missing_optional_fields(self):
        client = Mock(spec=PRSocialClient)
        client.get_services.return_value = {"services": [{"service_id": 7, "platform": "instagram", "action": "like"}]}
        client.list_accounts.return_value = {"total": 1, "accounts": [{"username": "acc_x"}]}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                text, kb = user_menu(private_update(1, 42, "/menu")["message"], 42, client, None, inbox,
                                     "menu:services:instagram:1", True, False)
                self.assertIn("`7`", text)
                self.assertIn("like", text)
                text2, _ = user_menu(private_update(1, 42, "/menu")["message"], 42, client, None, inbox,
                                     "menu:accounts:instagram:1", True, False)
                self.assertIn("@acc_x", text2)
            finally:
                inbox.close()


if __name__ == "__main__":
    unittest.main()
