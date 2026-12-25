import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import ANY, Mock, patch

from ig_engine import InstagramWebClient, normalize_proxy_url
from ig_worker import InstagramWorkerManager, onboard_instagram_account, ready_instagram_accounts
from multiuser import UpdateQueue, load_users
from prsocial import PRSocialAPIError, PRSocialClient
from telegram_bot import activate_user, handle_admin, main, poll, process_users, reply_to, user_menu
from webkey import WebKeyGate


class TaskFlowTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=PRSocialClient)

    def reply(self, text, sender=42, chat_type="private", owner=42, webkey=None):
        message = {"chat": {"type": chat_type}, "from": {"id": sender}, "text": text}
        return reply_to(message, owner, self.client, webkey)

    def test_take_and_process_order(self):
        self.client.get_order.return_value = {"response": {
            "id": 217931, "url": "https://example.com/task", "platform": "tiktok",
            "action": "follow", "reward": 0.001, "retry_after": 15,
        }}
        reply = self.reply("/take 12 @worker")
        self.client.get_order.assert_called_once_with(12, "@worker")
        self.assertIn("https://example.com/task", reply)
        self.assertIn("/done 217931 @worker", reply)

        for command, method, expected in (
            ("done", self.client.check_order, "Đã xác nhận"),
            ("skip", self.client.ignore_order, "Đã bỏ qua"),
            ("broken", self.client.cancel_order, "Đã báo link hỏng"),
        ):
            method.return_value = {"ok": True, "reward": 0.001}
            self.assertIn(expected, self.reply(f"/{command} 217931 @worker"))
            method.assert_called_once_with(217931, "@worker")

    def test_only_owner_can_run_prsocial_commands_in_private(self):
        self.assertIsNone(self.reply("/take 12 @worker", sender=43))
        self.assertIsNone(self.reply("/take 12 @worker", chat_type="group"))
        self.assertIsNone(self.reply("/take 12 @worker", owner=None))
        self.assertIn("42", self.reply("/id", owner=None))
        self.assertEqual(self.client.mock_calls, [])

    def test_wait_and_pending_results(self):
        self.client.get_order.side_effect = PRSocialAPIError("empty", retry_after=60)
        self.assertIn("60 giây", self.reply("/take 12 @worker"))
        self.client.get_order.assert_called_once()
        self.client.check_order.return_value = {"ok": True, "reward": 0.001, "status": "on_check"}
        self.assertIn("đang được PR.SOCIAL kiểm tra", self.reply("/done 217931 @worker"))

    def test_polling_sends_prsocial_order_and_advances_offset(self):
        client = PRSocialClient("prsa_test")
        order = {"response": {"id": 101, "url": "https://example.com/task"}}
        client.session.request = Mock(return_value=Mock(status_code=200, headers={}, json=lambda: order))
        session = Mock()
        updates = [{"update_id": 77, "message": {"text": "/take 12 @worker", "from": {"id": 42},
                                                "chat": {"id": 42, "type": "private"}}}]
        session.post.side_effect = [Mock(json=lambda: {"ok": True, "result": updates}),
                                    Mock(json=lambda: {"ok": True, "result": {}}), KeyboardInterrupt]

        with self.assertRaises(KeyboardInterrupt):
            poll(session, "123:test", 42, client)

        request = client.session.request.call_args.kwargs
        self.assertTrue(request["url"].endswith("/getOrder"))
        self.assertEqual(request["params"], {"service_id": 12, "account_identity": "@worker", "api_token": "prsa_test"})
        first_poll, send, next_poll = session.post.call_args_list
        self.assertEqual(first_poll.kwargs["json"]["offset"], 0)
        self.assertTrue(send.args[0].endswith("/sendMessage"))
        self.assertIn("/done 101 @worker", send.kwargs["json"]["text"])
        self.assertEqual(next_poll.kwargs["json"]["offset"], 78)

    @patch("webkey.time.monotonic")
    def test_webkey_cache_then_revocation_gates_prsocial(self, monotonic):
        monotonic.return_value = 10
        session = Mock()
        session.post.side_effect = [
            Mock(status_code=200, json=lambda: {"ok": True, "valid": True, "status": "active", "expiresAt": None}),
            Mock(status_code=403, json=lambda: {"ok": False, "valid": False, "status": "revoked"}),
        ]
        gate = WebKeyGate(session, "https://webkey.example/", "PRO-TEST", 42)
        self.client.get_services.return_value = {"services": []}

        self.assertIsNone(self.reply("/services", sender=43, webkey=gate))
        session.post.assert_not_called()
        for _ in range(2):
            self.assertIn("Không có kết quả", self.reply("/services", webkey=gate))
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.args[0], "https://webkey.example/api/verify")
        self.assertEqual(session.post.call_args.kwargs["json"]["deviceId"], "prsocial-telegram-42")
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])

        monotonic.return_value = 71
        self.assertIn("thu hồi", self.reply("/services", webkey=gate))
        self.assertEqual(self.client.get_services.call_count, 2)
        self.assertIn("/services", self.reply("/help", webkey=gate))

    @patch("webkey.time.time", return_value=1735689600)
    @patch("webkey.time.monotonic", return_value=10)
    def test_webkey_cache_respects_expiry_and_retry_after(self, monotonic, wall_clock):
        session = Mock()
        gate = WebKeyGate(session, "https://webkey.example", "PLUS-TEST", 42)
        session.post.side_effect = [
            Mock(status_code=200, json=lambda: {"ok": True, "valid": True, "status": "active",
                                              "expiresAt": "2025-01-01T00:00:03.000Z"}),
            Mock(status_code=429, headers={"Retry-After": "120"}),
        ]
        self.assertIsNone(gate.denial())
        monotonic.return_value = 14
        self.assertIsNotNone(gate.denial())
        monotonic.return_value = 130
        self.assertIsNotNone(gate.denial())
        self.assertEqual(session.post.call_count, 2)


def private_update(update_id, user_id, text):
    return {"update_id": update_id, "message": {"text": text, "from": {"id": user_id},
                                               "chat": {"id": user_id, "type": "private"}}}


class MultiUserTest(unittest.TestCase):
    def test_instagram_status_and_limits_use_official_client_methods(self):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.return_value = {"accounts": [{"state": "checking", "retry_after": 60}]}
        client.get_instagram_limits.return_value = {"accounts": [{"like": {
            "hour": {"used": 1, "cap": 5}, "day": {"used": 2, "cap": 10}, "wait": 25,
        }}]}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            status = private_update(1, 42, "/ig_status @sample_account")["message"]
            limits = private_update(2, 42, "/ig_limits @sample_account")["message"]
            self.assertIn("60 giây", reply_to(status, 42, client, inbox=inbox))
            self.assertIn("giờ 1/5 · ngày 2/10 · chờ 25 giây", reply_to(limits, 42, client, inbox=inbox))
            client.confirm_instagram_accounts.assert_called_once_with(usernames=["sample_account"])
            client.get_instagram_limits.assert_called_once_with(usernames=["sample_account"])
            inbox.close()

    def test_instagram_verify_requests_public_post_and_reports_unlinked(self):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.side_effect = [
            {"accounts": [{"state": "waiting", "post_url": "https://www.instagram.com/p/fixture/",
                            "until": "2026-12-22T09:00:00Z"}]},
            {"accounts": [], "not_linked": ["other"]},
        ]
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                message = private_update(1, 42, "/ig_verify @sample")["message"]
                reply = reply_to(message, 42, client, inbox=inbox)
                self.assertIn("https://www.instagram.com/p/fixture/", reply)
                self.assertIn("2026-12-22T09:00:00Z", reply)
                client.confirm_instagram_accounts.assert_called_once_with(usernames=["sample"], post=True)
                message["text"] = "/ig_verify other"
                self.assertIn("chưa liên kết", reply_to(message, 42, client, inbox=inbox))
                self.assertIn("Lệnh không hợp lệ", reply_to(dict(message, text="/link instagram other"), 42, client, inbox=inbox))
                client.add_accounts.assert_not_called()
            finally:
                inbox.close()

    def test_instagram_credentials_are_not_persisted_in_pending_updates(self):
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                source = ["/link instagram sessionid=fixture-value", "/ig_proxy sample http://u:proxy-secret@1.2.3.4:8080"]
                inbox.add([private_update(i, 42, text) for i, text in enumerate(source, 1)], {42})
                stored = inbox.db.execute("SELECT message FROM pending ORDER BY update_id").fetchall()
                self.assertEqual(len(stored), len(source))
                self.assertIn("/ig_reject_credentials", stored[0][0])
                self.assertNotIn("fixture-value", str(stored))
                self.assertNotIn("proxy-secret", str(stored))
            finally:
                inbox.close()

    def test_instagram_menu_buttons_only_act_on_current_assignment(self):
        worker = Mock(spec=PRSocialClient)
        worker.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 3},
        ]}
        worker.get_order.return_value = {"response": {"id": 8, "url": "https://example.com/task"}}
        worker.check_order.return_value = {"ok": True, "status": "on_check"}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            state = inbox.instagram_queue(42)
            state["accounts"] = ["sample_account"]
            inbox.save_instagram_queue(42, state)
            message = private_update(1, 42, "/menu")["message"]

            def menu(action):
                return user_menu(message, 42, worker, None, inbox, action, True, False)

            _, keyboard = menu("menu:home")
            home_cbs = [button["callback_data"] for row in keyboard for button in row]
            self.assertIn("menu:ig_run_pick", home_cbs)
            self.assertIn("menu:next", home_cbs)
            _, keyboard = menu("menu:next")
            self.assertEqual(keyboard[0][0]["url"], "https://example.com/task")
            done = keyboard[1][0]["callback_data"]
            worker.get_order.assert_called_once_with(2, "sample_account")
            self.assertIn("đang được PR.SOCIAL kiểm tra", menu(done)[0])
            self.assertIn("không còn được giữ", menu(done)[0])
            worker.check_order.assert_called_once_with(8, "sample_account")
            inbox.close()

    def test_user_menu_callback_requires_matching_private_chat(self):
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            updates = [{"update_id": update_id, "callback_query": {
                "id": str(update_id), "from": {"id": 42}, "data": "menu:instagram",
                "message": {"message_id": 11, "chat": {"id": chat_id, "type": "private"}},
            }} for update_id, chat_id in ((1, 43), (2, 42))]
            inbox.add(updates, {42})
            update_id, user_id, message = inbox.take()
            self.assertEqual((update_id, user_id, message["menu_callback"]["data"]), (2, 42, "menu:instagram"))
            inbox.close()

    def test_instagram_queue_rotates_after_quota_and_holds_one_order(self):
        worker = Mock(spec=PRSocialClient)
        worker.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 1},
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 1},
        ]}
        worker.get_order.side_effect = [
            {"response": {"id": number, "url": "https://example.com/task"}}
            for number in range(1, 6)
        ]
        worker.check_order.return_value = {"ok": True, "status": "on_check"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            inbox.add([private_update(1, 42, "@First\nsecond\nfirst")], {42})
            job = inbox.take()
            self.assertIn("Đã nhận 2 tên Instagram", reply_to(job[2], 42, worker, inbox=inbox))
            inbox.finish(*job[:2])
            worker.confirm_instagram_accounts.return_value = {"required": False, "accounts": []}
            for account in ("first", "second"):
                onboard_instagram_account(worker, inbox, 42, account)

            def reply(text):
                return reply_to(private_update(1, 42, text)["message"], 42, worker, inbox=inbox)

            reply("/ig_set mixed 2")
            self.assertIn("#1", reply("/ig_next"))
            self.assertIn("đang giữ", reply("/ig_next"))
            worker.get_order.assert_called_once_with(2, "first")
            inbox.close()
            inbox = UpdateQueue(path)
            self.assertIn("đang giữ", reply("/ig_next"))
            for number, account in [(1, "first"), (2, "first"), (3, "second"), (4, "second")]:
                self.assertIn("đang được PR.SOCIAL kiểm tra", reply(f"/done {number} {account}"))
                self.assertIn(f"#{number + 1}", reply("/ig_next"))
            self.assertEqual([call.args for call in worker.get_order.call_args_list],
                             [(2, "first"), (1, "first"), (2, "second"), (1, "second"), (2, "first")])
            self.assertEqual(inbox.instagram_queue(43)["accounts"], [])
            inbox.close()

    def test_instagram_tym_alias_keeps_custom_quota_and_selects_like_only(self):
        worker = Mock(spec=PRSocialClient)
        worker.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 3},
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 3},
        ]}
        worker.get_order.return_value = {"response": {"id": 9, "url": "https://example.com/task"}}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                user_id = 42
                state = inbox.instagram_queue(user_id)
                state["accounts"] = ["sample_account"]
                inbox.save_instagram_queue(user_id, state)
                message = private_update(1, user_id, "/ig_set tym 7")["message"]
                self.assertIn("7 nhiệm vụ", reply_to(message, user_id, worker, inbox=inbox))
                reply_to(dict(message, text="/ig_next"), user_id, worker, inbox=inbox)
                worker.get_order.assert_called_once_with(2, "sample_account")
                state = inbox.instagram_queue(user_id)
                self.assertEqual((state["mode"], state["quota"], state["issued"]), ("like", 7, 1))
            finally:
                inbox.close()

    def test_instagram_file_and_cookie_ingestion_do_not_persist_cookies_in_pending(self):
        worker = Mock(spec=PRSocialClient)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            document = private_update(2, 42, "")
            document["message"]["document"] = {"file_id": "txt-file", "file_name": "list.txt"}
            inbox.add([private_update(1, 42, "/ig_add user|private-cookie|some-proxy"), document], {42})
            self.assertNotIn(b"private-cookie", path.read_bytes())
            invalid = inbox.take()
            self.assertIn("Cookie", reply_to(invalid[2], 42, worker, inbox=inbox))
            inbox.finish(*invalid[:2])
            job = inbox.take()
            get_file = Mock(return_value="user|sessionid=abc; csrftoken=def|1.2.3.4:8080:pxu:pxp")
            reply = reply_to(job[2], 42, worker, inbox=inbox, get_file=get_file)
            self.assertIn("Đã lưu 1 cookie Instagram (1 kèm proxy)", reply)
            self.assertNotIn("sessionid=abc", reply)
            self.assertNotIn("pxp", reply)
            get_file.assert_called_once_with("txt-file")
            self.assertEqual(inbox.instagram_onboarding(42)["user"][0], "pending")
            saved = inbox.get_instagram_account(42, "user")
            self.assertEqual(saved["proxy"], "http://pxu:pxp@1.2.3.4:8080")
            inbox.close()

    @patch("telegram_bot.send_reply")
    @patch("telegram_bot.telegram", return_value=True)
    @patch("ig_worker.InstagramWebClient")
    def test_uploaded_instagram_is_linked_liked_and_promoted_after_restart(self, ig_factory, telegram, send):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.side_effect = [
            {"accounts": [], "not_linked": ["new_ig"]},
            {"accounts": [{"username": "new_ig", "state": "waiting", "post_url": "https://www.instagram.com/p/VERIFY/"}]},
            {"accounts": [{"username": "new_ig", "state": "confirmed"}]},
        ]
        client.add_accounts.return_value = {"added": 1}
        ig = ig_factory.return_value
        ig.cookie = "sessionid=fixture"
        ig.like_post.return_value = {"ok": True}
        users = {42: (client, None)}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            doc = private_update(1, 42, "")
            doc["message"].update(message_id=11, document={"file_name": "ig.txt", "file_id": "file-1"})
            inbox.add([doc], users)
            send.side_effect = lambda *a, **k: inbox.stop() if "Chờ PR.SOCIAL kiểm tra" in a[3] else None
            try:
                with patch("telegram_bot.read_instagram_file", return_value="new_ig|sessionid=fixture"):
                    with ThreadPoolExecutor(1) as workers:
                        future = workers.submit(process_users, inbox, "123:test", users)
                        try:
                            future.result(timeout=3)
                        finally:
                            inbox.stop()
                telegram.assert_called_once_with(ANY, "123:test", "deleteMessage", chat_id=42, message_id=11)
                client.add_accounts.assert_called_once_with("instagram", ["new_ig"])
                ig.like_post.assert_called_once_with("https://www.instagram.com/p/VERIFY/")
                self.assertEqual(inbox.instagram_onboarding(42)["new_ig"][0], "checking")
                self.assertEqual(ready_instagram_accounts(inbox, 42, ["new_ig"]), [])
            finally:
                inbox.close()

            inbox = UpdateQueue(path)
            try:
                self.assertEqual(inbox.instagram_onboarding(42)["new_ig"][0], "checking")
                inbox.set_instagram_onboarding(42, "new_ig", "checking", "", 0)
                send.side_effect = lambda *a, **k: inbox.stop()
                with ThreadPoolExecutor(1) as workers:
                    future = workers.submit(process_users, inbox, "123:test", users)
                    try:
                        future.result(timeout=3)
                    finally:
                        inbox.stop()
                self.assertEqual(ready_instagram_accounts(inbox, 42, ["new_ig"]), ["new_ig"])
                client.add_accounts.assert_called_once()
                ig.like_post.assert_called_once()
            finally:
                inbox.close()

    def test_account_on_site_stays_pending_and_does_not_block_ready_account(self):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.side_effect = [
            {"not_linked": ["new_ig"], "accounts": []},
            {"accounts": [{"username": "ready", "state": "confirmed"}]},
        ]
        client.add_accounts.return_value = {"on_site": ["new_ig"]}
        client.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 1},
        ]}
        client.get_order.return_value = {"response": {"id": 21, "url": "https://www.instagram.com/p/TEST/"}}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [], enroll=["new_ig", "ready"])
                result = onboard_instagram_account(client, inbox, 42, "new_ig")
                self.assertEqual(result["state"], "on_site")
                self.assertIn("website", result["message"])
                self.assertIn("gỡ", result["message"])
                onboard_instagram_account(client, inbox, 42, "ready")
                msg = private_update(1, 42, "/ig_next")["message"]
                self.assertIn("#21", reply_to(msg, 42, client, inbox=inbox))
                client.get_order.assert_called_once_with(2, "ready")
                client.add_accounts.assert_called_once_with("instagram", ["new_ig"])
                client.unlink_accounts.assert_not_called()
            finally:
                inbox.close()

    def test_existing_instagram_accounts_are_reconciled_once_on_database_upgrade(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            inbox.save_instagram_accounts(42, [{"username": "old", "cookie": "sessionid=fixture"}])
            inbox.save_instagram_queue(42, dict(inbox.instagram_queue(42), accounts=["old", "name_only"]))
            inbox.close()
            inbox = UpdateQueue(path)
            try:
                self.assertEqual(set(inbox.instagram_onboarding(42)), {"old", "name_only"})
                self.assertEqual(ready_instagram_accounts(inbox, 42, ["old", "name_only"]), [])
                inbox.set_instagram_onboarding(42, "old", "confirmed", "", None)
            finally:
                inbox.close()
            inbox = UpdateQueue(path)
            try:
                self.assertEqual(ready_instagram_accounts(inbox, 42, ["old", "name_only"]), ["old"])
            finally:
                inbox.close()

    @patch("telegram_bot.poll_multiuser")
    def test_single_owner_uses_instagram_queue(self, poll_multiuser):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            env = {"TELEGRAM_BOT_TOKEN": "123:fixture", "TELEGRAM_OWNER_ID": "42",
                   "PR_SOCIAL_API_TOKEN": "prsa_fixture", "TELEGRAM_QUEUE_DB": str(path)}
            with patch.dict(os.environ, env, clear=True):
                main()
            self.assertTrue(path.is_file())
            poll_multiuser.assert_called_once()
            _, token, profiles, _ = poll_multiuser.call_args.args
            self.assertEqual(token, "123:fixture")
            self.assertEqual(set(profiles), {42})

    @patch("telegram_bot.run_multiuser")
    def test_admin_config_defaults_to_self_service(self, multiuser):
        env = {"TELEGRAM_BOT_TOKEN": "123:fixture", "TELEGRAM_ADMIN_ID": "42",
               "WEBKEY_URL": "https://webkey.example"}
        with patch.dict(os.environ, env, clear=True):
            main()
        multiuser.assert_called_once_with("123:fixture", None, self_service=True)

    @patch("telegram_bot.run_multiuser")
    def test_admin_does_not_override_users_file_when_mode_is_unset(self, multiuser):
        env = {"TELEGRAM_BOT_TOKEN": "123:fixture", "TELEGRAM_ADMIN_ID": "42",
               "WEBKEY_URL": "https://webkey.example", "TELEGRAM_USERS_FILE": "users.json"}
        with patch.dict(os.environ, env, clear=True):
            main()
        multiuser.assert_called_once_with("123:fixture", "users.json")

    @patch("telegram_bot.send_reply")
    @patch("telegram_bot.telegram", return_value=True)
    def test_admin_menu_and_actions_are_scoped_to_admin_chat(self, telegram, send):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            worker = Mock(spec=PRSocialClient)
            users = {42: (worker, Mock(denial=lambda: None))}
            admin_id = 99

            def callback(update_id, sender, data):
                return {"update_id": update_id, "callback_query": {
                    "id": f"cb{update_id}", "from": {"id": sender}, "data": data,
                    "message": {"message_id": 11, "chat": {"id": admin_id, "type": "private"}},
                }}

            updates = [private_update(1, 42, "/admin"), callback(2, 42, "admin:lock:42:1"),
                       private_update(3, admin_id, "/admin"), callback(4, admin_id, "admin:lock:42:1"),
                       private_update(5, 42, "/take 1 worker"), callback(6, admin_id, "admin:unlock:42:1")]
            inbox.add(updates, users, self_service=True, admin_id=admin_id)
            replied = Event()
            send.side_effect = lambda *args, **kwargs: replied.set() if send.call_count == 5 else None
            with ThreadPoolExecutor(1) as workers:
                job = workers.submit(process_users, inbox, "123:test", users, "https://webkey.example", admin_id)
                try:
                    self.assertTrue(replied.wait(3))
                finally:
                    inbox.stop()
                job.result(timeout=3)

            denied, dashboard, locked, blocked, unlocked = send.call_args_list
            self.assertIn("dành cho quản trị viên", denied.args[3])
            self.assertIn("Hồ sơ đã kích hoạt: 1", dashboard.args[3])
            self.assertEqual(dashboard.kwargs["keyboard"][0][0]["callback_data"], "admin:users:1")
            self.assertIn("Đã khóa", locked.args[3])
            self.assertEqual(locked.kwargs["edit_id"], 11)
            self.assertIn("đang bị quản trị viên khóa", blocked.args[3])
            worker.get_order.assert_not_called()
            self.assertIn("Đã mở khóa", unlocked.args[3])
            self.assertEqual([call.kwargs["callback_query_id"] for call in telegram.call_args_list], ["cb4", "cb6"])
            self.assertEqual(inbox.blocked_users(), set())
            inbox.close()

    @patch("telegram_bot.time.sleep")
    @patch("telegram_bot.send_reply")
    @patch("telegram_bot.telegram", return_value=True)
    def test_deputy_can_broadcast_and_lock_users_but_cannot_change_admin_roles(self, telegram, send, _sleep):
        owner, deputy = 99, 77
        users = {user_id: (Mock(spec=PRSocialClient), None) for user_id in (42, 44, owner)}

        def callback(update_id, sender, data):
            return {"update_id": update_id, "callback_query": {
                "id": f"cb{update_id}", "from": {"id": sender}, "data": data,
                "message": {"message_id": 11, "chat": {"id": sender, "type": "private"}},
            }}

        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            try:
                message = private_update(1, owner, f"/admin_deputy {deputy}")["message"]
                result, _ = handle_admin(inbox, users, None, "123:test", owner, owner, 1, message, "admin:home")
                self.assertIn("Đã chỉ định", result)
            finally:
                inbox.close()

            inbox = UpdateQueue(path)
            try:
                self.assertEqual(inbox.deputy_admin_id(owner), deputy)
                self.assertFalse(inbox.is_admin(deputy, 100))
                inbox.add([
                    private_update(2, deputy, "/admin_deputy 42"),
                    callback(3, deputy, f"admin:lock:{owner}:1"),
                    callback(4, deputy, "admin:lock:44:1"),
                    private_update(5, deputy, "/broadcast Nội dung\nDòng thứ hai"),
                    callback(6, deputy, "admin:broadcast:send:5"),
                    callback(7, deputy, "admin:broadcast:send:5"),
                    private_update(8, owner, "/admin_deputy off"),
                    callback(9, deputy, "admin:unlock:44:1"),
                ], users, admin_id=owner)
                send.side_effect = lambda *a, **k: inbox.stop() if send.call_count == 8 else None
                with ThreadPoolExecutor(1) as workers:
                    future = workers.submit(process_users, inbox, "123:test", users, admin_id=owner)
                    try:
                        future.result(timeout=3)
                    finally:
                        inbox.stop()
                replies = [call.args[3] for call in send.call_args_list]
                self.assertIn("Chỉ quản trị viên", replies[0])
                self.assertIn("Không thể khóa", replies[1])
                self.assertIn("Xem trước", replies[3])
                self.assertIn("Đã gửi: 2/2", replies[4])
                self.assertIn("hết hiệu lực", replies[5])
                self.assertIn("dành cho quản trị viên", replies[7])
                delivered = [c.kwargs for c in telegram.call_args_list if c.args[2] == "sendMessage"]
                self.assertEqual([msg["chat_id"] for msg in delivered], [42, owner])
                self.assertTrue(all("Nội dung\nDòng thứ hai" in msg["text"] for msg in delivered))
                self.assertEqual(inbox.blocked_users(), {44})
                self.assertIsNone(inbox.deputy_admin_id(owner))
            finally:
                inbox.close()

    @patch("telegram_bot.PRSocialClient")
    def test_block_persists_and_prevents_activation_after_restart(self, pr):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            inbox.set_blocked(42, True)
            inbox.close()
            inbox = UpdateQueue(path)
            reply = activate_user(inbox, {}, 42, "KEY-NEW prsa_new", "https://webkey.example")
            self.assertIn("đang bị quản trị viên khóa", reply)
            pr.assert_not_called()
            self.assertFalse(inbox.save_profile(42, "prsa_new", "KEY-NEW"))
            inbox.set_blocked(42, False)
            self.assertTrue(inbox.save_profile(42, "prsa_new", "KEY-NEW"))
            inbox.close()

    @patch("telegram_bot.send_reply")
    @patch("telegram_bot.telegram", return_value=True)
    @patch("telegram_bot.WebKeyGate")
    @patch("telegram_bot.PRSocialClient")
    def test_self_service_deletes_message_and_activates_own_profile(self, pr, webkey, telegram, send):
        pr.return_value.get_services.return_value = {"services": []}
        webkey.return_value.denial.return_value = None
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            users = {}
            update = private_update(1, 42, "/activate PLUS-SPECIFIC prsa_activation_test")
            update["message"]["message_id"] = 17
            inbox.add([update], users, self_service=True)
            self.assertNotIn(b"prsa_activation_test", path.read_bytes())
            self.assertNotIn(b"PLUS-SPECIFIC", path.read_bytes())
            self.assertEqual(inbox.profiles(), {})

            send.side_effect = lambda *args: inbox.stop()
            process_users(inbox, "123:test", users, "https://webkey.example")
            telegram.assert_called_once()
            self.assertEqual(telegram.call_args.args[2], "deleteMessage")
            self.assertEqual(telegram.call_args.kwargs, {"chat_id": 42, "message_id": 17})
            self.assertIn("Đã kích hoạt", send.call_args.args[3])
            self.assertNotIn("prsa_activation_test", repr(send.call_args))
            self.assertEqual(inbox.profiles(), {42: ("prsa_activation_test", "PLUS-SPECIFIC")})
            self.assertIn("Telegram ID khác", activate_user(inbox, users, 43, "PLUS-OTHER prsa_activation_test",
                                                            "https://webkey.example"))
            pr.assert_called_once()
            inbox.close()

            inbox = UpdateQueue(path)
            inbox.add([private_update(2, 42, "/logout")], users, self_service=True)
            send.side_effect = lambda *args: inbox.stop()
            process_users(inbox, "123:test", users, "https://webkey.example")
            self.assertEqual(inbox.profiles(), {})
            self.assertEqual(users, {})
            inbox.close()

    @patch("telegram_bot.WebKeyGate")
    @patch("telegram_bot.PRSocialClient")
    def test_activation_keeps_previous_credentials_on_denial(self, pr, webkey):
        pr.return_value.get_services.return_value = {"services": []}
        webkey.return_value.denial.return_value = "Key WebKey đã bị thu hồi."
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            inbox.save_profile(42, "prsa_previous", "KEY-OLD")
            previous = (Mock(), Mock())
            users = {42: previous}
            result = activate_user(inbox, users, 42, "KEY-NEW prsa_new", "https://webkey.example")
            self.assertIn("thu hồi", result)
            self.assertIs(users[42], previous)
            self.assertEqual(inbox.profiles(), {42: ("prsa_previous", "KEY-OLD")})
            pr.return_value.session.close.assert_called_once()
            inbox.close()

    def test_rejects_shared_prsocial_token(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "users.json"
            config.write_text('''{
                "42": {"pr_social_api_token": "prsa_one", "webkey_license_key": "KEY-ONE"},
                "43": {"pr_social_api_token": "prsa_one", "webkey_license_key": "KEY-TWO"}
            }''', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "dùng chung"):
                load_users(config)

    def test_inbox_preserves_order_and_resumes_after_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            users = {42, 43}
            inbox.add([private_update(10, 42, "/take 1 account"), private_update(11, 42, "/done 5 account"),
                       private_update(12, 44, "/services"), private_update(13, 43, "/services")], users)
            first = inbox.take()
            second = inbox.take()
            self.assertEqual(first[:2], (10, 42))
            self.assertEqual(second[:2], (13, 43))
            inbox.finish(*first[:2])
            inbox.close()

            inbox = UpdateQueue(path)
            self.assertEqual(inbox.offset(), 14)
            self.assertEqual(inbox.take()[:2], (11, 42))
            self.assertEqual(inbox.take()[:2], (13, 43))
            inbox.close()

    @patch("telegram_bot.send_reply")
    def test_slow_account_does_not_block_other_user_or_mix_replies(self, send):
        slow_started, release_slow, fast_replied = Event(), Event(), Event()
        slow = Mock(spec=PRSocialClient)
        fast = Mock(spec=PRSocialClient)

        def slow_order(*_):
            slow_started.set()
            release_slow.wait(4)
            return {"response": {"id": 99, "url": "https://example.com/slow"}}

        def record_reply(_session, _token, message, _reply):
            if message["chat"]["id"] == 43:
                fast_replied.set()

        slow.get_order.side_effect = slow_order
        fast.get_order.return_value = {"response": {"id": 100, "url": "https://example.com/fast"}}
        send.side_effect = record_reply
        users = {42: (slow, Mock(denial=lambda: None)), 43: (fast, Mock(denial=lambda: None))}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            with ThreadPoolExecutor(2) as workers:
                jobs = [workers.submit(process_users, inbox, "123:test", users) for _ in range(2)]
                try:
                    inbox.add([private_update(1, 42, "/take 1 @same")], users)
                    self.assertTrue(slow_started.wait(2))
                    inbox.add([private_update(2, 43, "/take 2 @same")], users)
                    self.assertTrue(fast_replied.wait(2))
                    slow.get_order.assert_called_once_with(1, "@same")
                    fast.get_order.assert_called_once_with(2, "@same")
                finally:
                    release_slow.set()
                    inbox.stop()
                for job in jobs:
                    job.result(timeout=3)
            inbox.close()
        replies = {call.args[2]["chat"]["id"]: call.args[3] for call in send.call_args_list}
        self.assertIn("/done 99 @same", replies[42])
        self.assertIn("/done 100 @same", replies[43])


class InstagramCookieWorkerTest(unittest.TestCase):
    def test_ig_add_proxy_list_and_check_cookie(self):
        client = Mock(spec=PRSocialClient)
        client.add_accounts_chunked.return_value = [{"added": 2, "reactivated": 0, "already_yours": 0}]
        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1_new"
        fake_ig.verify_auth.return_value = {"ok": True, "detail": "Cookie hợp lệ (ds_user_id: 123)."}

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                updates = [
                    private_update(1, 42, "acc_one|sessionid=s1; csrftoken=c1\nacc_two|sessionid=s2; csrftoken=c2"),
                    private_update(2, 42, "acc_one|127.0.0.1:8080:pxu:pxp\nacc_two|socks5://10.0.0.2:1080"),
                ]
                inbox.add(updates, {42})
                for _ in range(2):
                    uid, u, msg = inbox.take()
                    reply = reply_to(msg, 42, client, inbox=inbox)
                    inbox.finish(uid, u)
                    self.assertNotIn("s1", reply)
                    self.assertNotIn("pxp", reply)

                acc_list = reply_to(private_update(3, 42, "/ig_accounts")["message"], 42, client, inbox=inbox)
                self.assertIn("@acc_one", acc_list)
                self.assertIn("http://***@127.0.0.1:8080", acc_list)
                self.assertNotIn("pxp", acc_list)

                chk = reply_to(
                    private_update(4, 42, "/ig_check acc_one")["message"],
                    42, client, inbox=inbox,
                    ig_client_factory=lambda **_kw: fake_ig,
                )
                self.assertIn("Cookie hợp lệ", chk)
                self.assertEqual(inbox.get_instagram_account(42, "acc_one")["cookie"], "sessionid=s1; csrftoken=c1_new")
            finally:
                inbox.close()

    def test_ig_next_executes_follow_and_like_and_handles_errors(self):
        client = Mock(spec=PRSocialClient)
        client.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 5},
            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 5},
        ]}
        client.get_order.side_effect = [
            {"response": {"id": 101, "url": "https://www.instagram.com/p/ABC123/", "action": "like", "reward": 0.002}},
            {"response": {"id": 102, "url": "https://www.instagram.com/target_user/", "action": "follow", "reward": 0.003}},
            {"response": {"id": 103, "url": "https://www.instagram.com/p/DEAD/", "action": "like", "reward": 0.002}},
            {"response": {"id": 104, "url": "https://www.instagram.com/other/", "action": "follow", "reward": 0.003}},
        ]
        client.check_order.return_value = {"ok": True, "status": "on_check", "reward": 0.002}
        client.cancel_order.return_value = {"ok": True}
        client.ignore_order.return_value = {"ok": True}

        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"
        fake_ig.execute_action.side_effect = [
            {"ok": True, "action": "like", "target": "ABC123"},
            {"ok": True, "action": "follow", "target": "target_user"},
            {"ok": False, "not_found": True, "error": "Bài viết không tồn tại (404)"},
            {"ok": False, "auth_expired": True, "error": "Cookie hết hạn"},
        ]

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "worker_ig", "cookie": "sessionid=s1; csrftoken=c1", "proxy": ""}])
                state = inbox.instagram_queue(42)
                state["accounts"] = ["worker_ig"]
                inbox.save_instagram_queue(42, state)

                def next_cmd():
                    return reply_to(
                        private_update(1, 42, "/ig_next")["message"],
                        42, client, inbox=inbox,
                        ig_client_factory=lambda **_kw: fake_ig,
                    )

                self.assertIn("Tự động Like".lower(), next_cmd().lower())
                self.assertIn("Tự động Follow".lower(), next_cmd().lower())
                self.assertIn("link hỏng", next_cmd().lower())
                self.assertIn("hết hạn", next_cmd().lower())
                client.check_order.assert_any_call(101, "worker_ig")
                client.check_order.assert_any_call(102, "worker_ig")
                client.cancel_order.assert_called_once_with(103, "worker_ig")
                client.ignore_order.assert_called_once_with(104, "worker_ig")
                self.assertEqual(inbox.get_instagram_account(42, "worker_ig")["status"], "auth_expired")
                self.assertIsNone(inbox.instagram_queue(42)["assignment"])
            finally:
                inbox.close()

    def test_ig_verify_auto_likes_confirmation_post(self):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.side_effect = [
            {"accounts": [{"username": "worker_ig", "state": "none"}]},
            {"accounts": [{"username": "worker_ig", "state": "waiting", "post_url": "https://www.instagram.com/p/VERIFY1/"}]},
        ]
        client.get_services.return_value = {"services": []}
        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"
        fake_ig.like_post.return_value = {"ok": True, "action": "like", "target": "VERIFY1"}

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "worker_ig", "cookie": "sessionid=s1; csrftoken=c1", "proxy": ""}])
                reply = reply_to(
                    private_update(1, 42, "/ig_verify worker_ig")["message"],
                    42, client, inbox=inbox,
                    ig_client_factory=lambda **_kw: fake_ig,
                )
                self.assertIn("Đã tự động Like bài xác minh", reply)
                fake_ig.like_post.assert_called_once_with("https://www.instagram.com/p/VERIFY1/")
            finally:
                inbox.close()

    def test_ig_run_worker_executes_orders_and_stops(self):
        client = Mock(spec=PRSocialClient)
        client.get_instagram_limits.return_value = {"accounts": [{"username": "worker_ig", "like": {"wait": 0}, "follow": {"wait": 0}}]}
        client.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "like", "service_id": 2, "available": 5, "delay": 1},
        ]}
        client.get_order.side_effect = [
            {"response": {"id": 201, "url": "https://www.instagram.com/p/P1/", "action": "like", "reward": 0.002, "retry_after": 1}},
            {"response": {"id": 202, "url": "https://www.instagram.com/p/P2/", "action": "like", "reward": 0.003, "retry_after": 1}},
        ]
        client.check_order.return_value = {"ok": True, "status": "on_check", "reward": 0.002}

        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"
        fake_ig.execute_action.return_value = {"ok": True, "action": "like", "target": "P"}

        done_event = Event()
        notifications = []

        def notify(text):
            notifications.append(text)
            if "Kết thúc Auto IG" in text:
                done_event.set()

        manager = InstagramWorkerManager()
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "worker_ig", "cookie": "sessionid=s1; csrftoken=c1", "proxy": ""}])
                state = inbox.instagram_queue(42)
                state["accounts"] = ["worker_ig"]
                state["delay"] = 1
                inbox.save_instagram_queue(42, state)

                start_msg = reply_to(
                    private_update(1, 42, "/ig_run 2")["message"],
                    42, client, inbox=inbox,
                    worker_manager=manager, notify=notify,
                    ig_client_factory=lambda **_kw: fake_ig,
                )
                self.assertIn("Đã bật Auto IG", start_msg)
                self.assertTrue(done_event.wait(5))

                self.assertEqual(client.check_order.call_count, 2)
                self.assertTrue(any("Đã xử lý: 2 đơn" in msg for msg in notifications))
            finally:
                manager.stop_all()
                inbox.close()


class InstagramEngineTest(unittest.TestCase):
    LIKE_URL = "https://www.instagram.com/p/DhR7fDLhmM8/"
    LIKE_ID = "4058286357700043580"

    def like_page(self, *, liked=False, include_target=True):
        items = [
            {"pk": "123", "code": "AnotherPost", "organic_tracking_token": "wrong-token", "has_liked": True},
        ]
        if include_target:
            items.append({
                "id": f"{self.LIKE_ID}_55555", "pk": self.LIKE_ID, "code": "DhR7fDLhmM8",
                "organic_tracking_token": "post-token", "has_liked": liked,
            })
        data = {
            "require": [
                ["DTSGInitialData", [], {"token": "dtsg123"}],
                ["LSD", [], {"token": "lsd123"}],
            ],
            "sjsNonce": "page-nonce",
            "actorID": "999",
            "data": {"xdt_api__v1__media__shortcode__web_info": {"items": items}},
        }
        return Mock(
            status_code=200, url=self.LIKE_URL, cookies={}, headers={},
            text=f'<script type="application/json">{json.dumps(data, separators=(",", ":"))}</script>',
        )

    def like_response(self, media_id, liked=True):
        data = {"data": {"xig_media_like": {"media": {"id": media_id, "has_liked": liked}}}}
        return Mock(status_code=200, text="for (;;);" + json.dumps(data), cookies={}, headers={})

    def test_normalize_proxy_formats(self):
        self.assertEqual(normalize_proxy_url("1.2.3.4:8080"), "http://1.2.3.4:8080")
        self.assertEqual(normalize_proxy_url("1.2.3.4:8080:user:p@ss"), "http://user:p%40ss@1.2.3.4:8080")
        self.assertEqual(normalize_proxy_url("socks5|user:pass:1.2.3.4:1080"), "socks5://user:pass@1.2.3.4:1080")
        self.assertEqual(normalize_proxy_url("clear"), "")

    def test_follow_target_and_like_post_and_verify_auth(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        html = (
            '["DTSGInitialData",[],{"token":"dtsg123"}]'
            '["LSD",[],{"token":"lsd123"}]'
            '"actorID":"999""profile_id":"55555"'
        )
        ig.session = Mock()
        ig.session.get.return_value = Mock(status_code=200, url="https://www.instagram.com/target/", text=html, cookies={})
        ig.session.post.side_effect = [
            Mock(status_code=200, text="for (;;);" + '{"data":{"xdt_create_friendship":{"username":"target","friendship_status":{"following":true}}}}', cookies={}),
            self.like_response(self.LIKE_ID),
        ]

        f_res = ig.follow_target("https://www.instagram.com/target/")
        self.assertTrue(f_res["ok"])
        self.assertEqual(f_res["action"], "follow")
        self.assertEqual(f_res["target"], "target")

        ig.session.get.return_value = self.like_page()
        l_res = ig.like_post(self.LIKE_URL)
        self.assertTrue(l_res["ok"])
        self.assertEqual(l_res["action"], "like")
        self.assertEqual(l_res["via"], "graphql")
        req = ig.session.post.call_args
        self.assertEqual(req.args[0], "https://www.instagram.com/api/graphql")
        self.assertEqual(req.kwargs["headers"]["x-fb-entry-nonce"], "page-nonce")
        form = req.kwargs["data"]
        self.assertEqual(form["fb_api_req_friendly_name"], "usePolarisLikeMediaXIGLikeMutation")
        self.assertEqual(form["doc_id"], "29239450962377927")
        variables = json.loads(form["variables"])["input"]
        self.assertEqual(variables["media_id"], self.LIKE_ID)
        self.assertEqual(variables["tracking_token"], "post-token")
        self.assertEqual(variables["container_module"], "single_post")

        ig.session.get.return_value = Mock(status_code=200, json=lambda: {"status": "ok", "user": {"pk": 999}}, cookies={})
        self.assertTrue(ig.verify_auth()["ok"])
        self.assertIn("/accounts/current_user/", ig.session.get.call_args.args[0])
        ig.session.get.return_value.json = Mock(side_effect=ValueError)
        self.assertFalse(ig.verify_auth()["ok"])
        ig.session.get.return_value.json = lambda: {"status": "ok", "user": {"pk": 1000}}
        self.assertFalse(ig.verify_auth()["ok"])

    def test_verify_auth_uses_only_the_settings_viewer_after_home_redirect(self):
        ig = InstagramWebClient(cookie="sessionid=fixture; ds_user_id=999")
        self.addCleanup(ig.close)
        api = Mock(status_code=302, url="https://www.instagram.com/api/v1/accounts/current_user/",
                   headers={"Location": "/"})
        page = Mock(status_code=200, url="https://www.instagram.com/accounts/edit/", cookies={}, headers={})
        viewer = '["PolarisViewer",[],{"data":{"username":"fixture","id":"999"}}]'
        for html, expected in ((viewer, True), (viewer.replace("999", "888"), False),
                               ('<form>Log in</form>{"id":"999","username":"fixture"}', False)):
            with self.subTest(html=html), patch.object(ig.session, "get", side_effect=[api, page]) as get:
                page.text = html
                result = ig.verify_auth()
                self.assertEqual(result["ok"], expected)
                self.assertFalse(result.get("auth_expired"))
                self.assertEqual(get.call_args.args[0], "https://www.instagram.com/accounts/edit/")
                self.assertFalse(get.call_args.kwargs["allow_redirects"])
        for status, location, flag in ((302, "/accounts/login/", "auth_expired"), (429, "", "rate_limited")):
            api.status_code, api.headers = status, {"Location": location}
            with patch.object(ig.session, "get", return_value=api) as get:
                self.assertTrue(ig.verify_auth()[flag])
                get.assert_called_once()

    def test_like_post_404_distinguishes_live_page_from_deleted_page(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        ig.session = Mock()
        ig.session.post.return_value = Mock(status_code=404, text="not found", cookies={}, headers={})
        ig.session.get.return_value = self.like_page()
        live_res = ig.like_post(self.LIKE_URL)
        self.assertFalse(live_res["ok"])
        self.assertFalse(live_res.get("not_found", False))
        self.assertIn("404", live_res["error"])

        # Deleted page (HTTP 404 on post GET) -> MUST mark not_found=True
        ig.session.get.return_value = Mock(
            status_code=404,
            url="https://www.instagram.com/p/MissingPost/",
            text="Not Found",
            cookies={},
            headers={},
        )
        dead_res = ig.like_post("https://www.instagram.com/p/MissingPost/")
        self.assertFalse(dead_res["ok"])
        self.assertTrue(dead_res.get("not_found", False))
        ig.session.post.assert_called_once()

    def test_like_requires_confirmation_for_same_media(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        ig.session = Mock()
        ig.session.get.return_value = self.like_page()
        for media_id, liked in (("123", True), (self.LIKE_ID, False)):
            with self.subTest(media_id=media_id, liked=liked):
                ig.session.post.return_value = self.like_response(media_id, liked)
                self.assertFalse(ig.like_post(self.LIKE_URL)["ok"])

    def test_like_skips_post_if_already_liked_or_target_missing(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        ig.session = Mock()
        ig.session.get.return_value = self.like_page(liked=True)
        self.assertEqual(ig.like_post(self.LIKE_URL)["via"], "already_liked")
        ig.session.get.return_value = self.like_page(include_target=False)
        self.assertFalse(ig.like_post(self.LIKE_URL)["ok"])
        ig.session.post.assert_not_called()

    def test_instagram_403_does_not_revoke_cookie_or_absorb_logged_out_session(self):
        cookie = "sessionid=valid; ds_user_id=42"
        ig = InstagramWebClient(cookie=cookie)
        ig.session = Mock()
        ig.session.get.return_value = Mock(
            status_code=403, url=self.LIKE_URL, headers={}, cookies={"sessionid": "deleted"}, text="Forbidden",
        )
        result = ig.like_post(self.LIKE_URL)
        self.assertIn("403", result["error"])
        self.assertFalse(result.get("auth_expired"))
        self.assertEqual(ig.cookie, cookie)


class InteractiveMenuUXTest(unittest.TestCase):
    def test_cookie_buttons_clear_only_selected_users_cookies(self):
        client = Mock(spec=PRSocialClient)
        msg = private_update(1, 42, "/menu")["message"]
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                accounts = [{"username": name, "cookie": f"sessionid={name}", "proxy": "http://fixture:8080"}
                            for name in ["all"] + [f"ig{i:02}" for i in range(10)]]
                inbox.save_instagram_accounts(42, accounts)
                inbox.save_instagram_accounts(43, accounts[:1])
                def menu(action):
                    return user_menu(msg, 42, client, None, inbox, action, True, False)

                def buttons(action):
                    return {b["text"]: b["callback_data"] for row in menu(action)[1] for b in row}

                entry = buttons("menu:import")["🗑 Xóa cookie Instagram"]
                self.assertIn(entry, buttons("menu:ig_list:1").values())
                first = buttons(entry)
                self.assertIn("@ig09", buttons(first["Sau ▶️"]))
                ask = buttons(first["@all"])  # 'all' is a valid single username
                self.assertEqual(buttons(ask["↩️ Hủy"]), first)
                snapshot = inbox.get_instagram_account(42, "all")
                menu(ask["🗑 Xác nhận xóa"])
                self.assertFalse(inbox.update_instagram_session(42, snapshot, "sessionid=stale", "ok"))
                self.assertEqual(inbox.get_instagram_account(42, "all")["proxy"], snapshot["proxy"])
                self.assertNotIn("all", inbox.usable_instagram_names(42))
                self.assertEqual(len(inbox.instagram_names_with_cookie(42)), 10)
                clear_all = buttons(first["🗑 Xóa tất cả cookie"])["🗑 Xác nhận xóa"]
                self.assertIn("10 cookie", menu(clear_all)[0])
                self.assertIn("Không còn cookie", menu(clear_all)[0])
                self.assertEqual(len(inbox.list_instagram_accounts(42)), 11)
                self.assertEqual(inbox.instagram_names_with_cookie(42), [])
                self.assertEqual(inbox.instagram_names_with_cookie(43), ["all"])
            finally:
                inbox.close()

    def test_worker_does_not_count_broken_orders_toward_target_and_records_error(self):
        client = Mock(spec=PRSocialClient)
        client.get_services.return_value = {"services": [
            {"service_id": 11, "platform": "instagram", "action": "follow", "available": 10, "delay": 1},
        ]}
        client.get_order.side_effect = [
            {"response": {"id": 500, "url": "https://www.instagram.com/dead_acc/", "reward": 0.002, "retry_after": 1}},
            {"response": {"id": 501, "url": "https://www.instagram.com/live_acc/", "reward": 0.002, "retry_after": 1}},
        ]
        client.check_order.return_value = {"ok": True, "status": "on_check", "reward": 0.002}
        client.cancel_order.return_value = {"ok": True}
        fake_ig = Mock()
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"
        fake_ig.execute_action.side_effect = [
            {"ok": False, "not_found": True, "error": "Tài khoản IG @dead_acc không tồn tại (404)."},
            {"ok": True, "action": "follow", "target": "live_acc"},
        ]

        done_event = Event()
        notifications = []

        def notify(text):
            notifications.append(text)
            if "Kết thúc Auto IG" in text:
                done_event.set()

        manager = InstagramWorkerManager()
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "ig_u1", "cookie": "sessionid=s1; csrftoken=c1", "proxy": ""}])
                state = inbox.instagram_queue(42)
                state["accounts"] = ["ig_u1"]
                state["mode"] = "follow"
                state["delay"] = 1
                inbox.save_instagram_queue(42, state)

                reply_to(
                    private_update(1, 42, "/ig_run 1")["message"],
                    42, client, inbox=inbox,
                    worker_manager=manager, notify=notify,
                    ig_client_factory=lambda **_kw: fake_ig,
                )
                self.assertTrue(done_event.wait(5))

                client.cancel_order.assert_called_once_with(500, "ig_u1")
                client.check_order.assert_called_once_with(501, "ig_u1")
                self.assertTrue(any("Đã xử lý: 1 đơn" in m and "hỏng: 1" in m for m in notifications))
            finally:
                manager.stop_all()
                inbox.close()

    def test_interactive_settings_pagination_and_confirmations(self):
        client = Mock(spec=PRSocialClient)
        client.get_services.return_value = {"services": [
            {"service_id": 1, "platform": "instagram", "name": "IG Follow", "available": 10, "reward": 0.002},
            {"service_id": 2, "platform": "tiktok", "name": "TT Follow", "available": 5, "reward": 0.001},
        ]}
        client.confirm_instagram_accounts.return_value = {"accounts": [{"username": "acc_one", "state": "confirmed"}]}
        client.get_instagram_limits.return_value = {"accounts": [{"like": {"hour": {"used": 0, "cap": 10}, "day": {"used": 0, "cap": 50}, "wait": 0}}]}

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "acc_one", "cookie": "sessionid=s1; csrftoken=c1", "proxy": ""}])
                state = inbox.instagram_queue(42)
                state["accounts"] = ["acc_one"]
                inbox.save_instagram_queue(42, state)
                msg = private_update(1, 42, "/menu")["message"]

                # Home menu has no non-IG clutter and includes direct Auto IG controls
                home_text, home_kb = user_menu(msg, 42, client, None, inbox, "menu:home", True, False)
                self.assertIn("Auto Instagram", home_text)
                home_labels = [b["text"] for row in home_kb for b in row]
                self.assertIn("🚀 Bật Auto IG", home_labels)

                # Proxy .txt uploaded without caption auto-attaches cleanly
                proxy_reply = reply_to(
                    private_update(1, 42, "/ig_add")["message"] | {"ig_file": "f_px"},
                    42, client, inbox=inbox, get_file=lambda _fid: "10.0.0.1:8080:u:p",
                )
                self.assertIn("tự nhận diện & cập nhật proxy", proxy_reply)

                # Settings live checkmarks update
                text, kb = user_menu(msg, 42, client, None, inbox, "menu:mode:follow", True, False)
                self.assertIn("Follow", text)
                self.assertIn("✅ ➕ Follow", [b["text"] for row in kb for b in row])

                text, kb = user_menu(msg, 42, client, None, inbox, "menu:delay:30", True, False)
                self.assertIn("30 giây", text)
                self.assertIn("✅ ⏱ 30s", [b["text"] for row in kb for b in row])

                # Filtered services exclude TikTok/X/TG/GitHub buttons and handle 'all' filter properly
                svc_text, svc_kb = user_menu(msg, 42, client, None, inbox, "menu:services:instagram:1", True, False)
                self.assertIn("IG Follow", svc_text)
                self.assertNotIn("TT Follow", svc_text)
                svc_btn_labels = [b["text"] for row in svc_kb for b in row]
                self.assertIn("• IG", svc_btn_labels)
                self.assertFalse(any(k in lbl for lbl in svc_btn_labels for k in ("TikTok", "TG", "GitHub")))

                all_svc_text, _ = user_menu(msg, 42, client, None, inbox, "menu:services:all:1", True, False)
                self.assertIn("IG Follow", all_svc_text)

                list_text, list_kb = user_menu(msg, 42, client, None, inbox, "menu:ig_list:1", True, False)
                self.assertIn("@acc_one", list_text)
                self.assertIn("🗑 Xóa toàn bộ IG", [b["text"] for row in list_kb for b in row])

                pr_text, _ = user_menu(msg, 42, client, None, inbox, "menu:ig_pr", True, False)
                self.assertIn("Đã xác minh", pr_text)

                # Two-step clear confirmation
                ask_text, ask_kb = user_menu(msg, 42, client, None, inbox, "menu:ig_remove_ask", True, False)
                self.assertIn("Xác nhận xóa toàn bộ", ask_text)
                self.assertIn("menu:ig_remove_confirm", [b["callback_data"] for row in ask_kb for b in row])

                done_text, _ = user_menu(msg, 42, client, None, inbox, "menu:ig_remove_confirm", True, False)
                self.assertIn("Đã xóa toàn bộ", done_text)
                self.assertEqual(inbox.list_instagram_accounts(42), [])
            finally:
                inbox.close()

    def test_ig_verify_all_handles_multiple_accounts(self):
        client = Mock(spec=PRSocialClient)
        client.confirm_instagram_accounts.return_value = {"accounts": [{"state": "confirmed"}]}
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [
                    {"username": "u1", "cookie": "sessionid=a; csrftoken=b", "proxy": ""},
                    {"username": "u2", "cookie": "sessionid=c; csrftoken=d", "proxy": ""},
                ])
                reply = reply_to(private_update(1, 42, "/ig_verify all")["message"], 42, client, inbox=inbox)
                self.assertIn("@u1", reply)
                self.assertIn("@u2", reply)
                self.assertEqual(client.confirm_instagram_accounts.call_count, 2)
            finally:
                inbox.close()


if __name__ == "__main__":
    unittest.main()
