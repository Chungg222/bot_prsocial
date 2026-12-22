import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from multiuser import UpdateQueue, load_users
from prsocial import PRSocialAPIError, PRSocialClient
from telegram_bot import activate_user, main, poll, process_users, reply_to, user_menu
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
            self.assertIn("menu:instagram", [button["callback_data"] for row in keyboard for button in row])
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
            self.assertIn("Đã thêm 2", reply_to(job[2], 42, worker, inbox=inbox))
            inbox.finish(*job[:2])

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

    def test_instagram_file_is_queued_without_storing_pasted_credentials(self):
        worker = Mock(spec=PRSocialClient)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            document = private_update(2, 42, "")
            document["message"]["document"] = {"file_id": "txt-file", "file_name": "list.txt"}
            inbox.add([private_update(1, 42, "/ig_add user|private-cookie|some-proxy"), document], {42})
            invalid = inbox.take()
            self.assertIn("chỉ gồm một tên", reply_to(invalid[2], 42, worker, inbox=inbox))
            self.assertNotIn(b"private-cookie", path.read_bytes())
            inbox.finish(*invalid[:2])
            job = inbox.take()
            get_file = Mock(return_value=["user"])
            self.assertIn("Đã thêm 1", reply_to(job[2], 42, worker, inbox=inbox, get_file=get_file))
            get_file.assert_called_once_with("txt-file")
            self.assertEqual(worker.mock_calls, [])
            inbox.close()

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


if __name__ == "__main__":
    unittest.main()
