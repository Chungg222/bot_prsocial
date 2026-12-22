import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from multiuser import UpdateQueue, load_users
from prsocial import PRSocialAPIError, PRSocialClient
from telegram_bot import activate_user, main, poll, process_users, reply_to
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
