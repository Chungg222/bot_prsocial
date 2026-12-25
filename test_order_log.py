"""Kiểm thử ghi log và tùy chọn hiển thị log theo hồ sơ Telegram."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import InstagramWorkerManager
from multiuser import UpdateQueue
from order_log import ORDER_LOG, OrderTrace, emit_order_failure, format_user_log, route_tag
from prsocial import PRSocialAPIError, PRSocialClient
from telegram_bot import reply_to, user_menu


class OrderDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        ORDER_LOG.clear()

    def tearDown(self):
        ORDER_LOG.clear()

    def test_report_failure_pins_point_of_failure_when_display_is_enabled(self):
        trace = OrderTrace(42, "acc_a", session="U42-test", mode="auto",
                           proxy="socks5://user:SECRETPASS@10.0.0.9:1080",
                           api_token="prsa_SUPERSECRET_TOKEN")
        trace.set_order(4598383, "follow", "quannampro")
        trace.identity = "khớp"
        trace.stage("pickup", ok=True, status=200, elapsed=0.2)
        trace.stage("ig_context", ok=True, status=200, elapsed=0.4)
        trace.stage("ig_action", ok=True, status=200, elapsed=0.8)
        trace.stage("report", ok=False, status=429, code="flood",
                    detail="Lỗi API [flood] (HTTP 429)", elapsed=0.1)

        notices = []
        with patch("builtins.print") as printer:
            message = emit_order_failure(trace, show_details=True, notify=notices.append)

        printed = printer.call_args.args[0]
        payload = json.loads(printed.split("[ORDER_FAIL] ", 1)[1])
        self.assertEqual(payload["error_stage"], "report")
        self.assertEqual(payload["error_code"], "flood")
        self.assertEqual(payload["order_id"], 4598383)
        self.assertEqual(payload["route"], route_tag("socks5://user:SECRETPASS@10.0.0.9:1080"))
        self.assertNotEqual(payload["route"], "direct")
        self.assertNotEqual(payload["key"], "key#unknown")
        self.assertIn("Điểm dừng: Báo kết quả PR.SOCIAL", message)
        self.assertIn("flood", message)
        self.assertIn("4598383", message)
        self.assertEqual(notices, [message])
        for text in (message, printed, format_user_log(42)):
            self.assertNotIn("SECRETPASS", text)
            self.assertNotIn("prsa_SUPERSECRET_TOKEN", text)
            self.assertNotIn("10.0.0.9", text)
            self.assertNotIn("socks5://", text)
        self.assertIn("Chưa có đơn lỗi", format_user_log(99))

    def test_display_off_by_default_and_preference_survives_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            inbox = UpdateQueue(path)
            message = {"chat": {"type": "private", "id": 42}, "from": {"id": 42}, "text": "/ig_error_log on"}
            client = Mock(spec=PRSocialClient)
            try:
                inbox.save_instagram_queue(42, inbox.instagram_queue(42))
                self.assertFalse(inbox.shows_order_logs(42))
                notify = Mock()
                with patch("builtins.print"):
                    self.assertEqual(emit_order_failure(OrderTrace(42, "ig"), notify=notify), "")
                notify.assert_not_called()
                self.assertTrue(ORDER_LOG.recent(42))
                self.assertIn("Đã bật", reply_to(message, 42, client, inbox=inbox))
            finally:
                inbox.close()
            inbox = UpdateQueue(path)
            try:
                self.assertTrue(inbox.shows_order_logs(42))
                self.assertFalse(inbox.shows_order_logs(43))
                _, keyboard = user_menu(message, 42, client, None, inbox, "menu:log:off", False, False)
                self.assertFalse(inbox.shows_order_logs(42))
                self.assertIn("menu:log:on", [b["callback_data"] for row in keyboard for b in row])
            finally:
                inbox.close()

    def test_pickup_failure_is_logged_for_correct_user_only(self):
        manager = InstagramWorkerManager()
        logged, notices = Event(), []
        client = Mock(spec=PRSocialClient)
        client.api_token = "prsa_KEY_ONE"
        client.get_instagram_limits.return_value = {"accounts": []}
        client.get_services.return_value = {"services": [
            {"platform": "instagram", "action": "follow", "service_id": 1, "available": 5},
        ]}
        client.get_order.side_effect = PRSocialAPIError("flood", status_code=429, retry_after=5,
                                                        data={"detail": "too many requests"})
        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                inbox.save_instagram_accounts(42, [{"username": "ig_42", "cookie": "sessionid=SECRET1"}])
                inbox.set_order_log_display(42, True)
                state = inbox.instagram_queue(42)
                state.update(accounts=["ig_42"], mode="follow")
                inbox.save_instagram_queue(42, state)

                def notify(text):
                    notices.append(text)
                    if "Log đơn lỗi" in text:
                        logged.set()

                manager.start(42, client, None, inbox, notify, max_orders=1,
                              ig_client_factory=lambda **_: Mock(cookie="sessionid=SECRET1"))
                self.assertTrue(logged.wait(5), notices)
                detail = [t for t in notices if "Log đơn lỗi" in t]
                self.assertEqual(len(detail), 1)
                self.assertIn("Nhận đơn PR.SOCIAL: LỖI (HTTP 429, flood", detail[0])
                self.assertIn("Điểm dừng: Nhận đơn PR.SOCIAL — flood", detail[0])
                self.assertNotIn("SECRET1", detail[0])
                self.assertIn("flood", reply_to({"chat": {"type": "private", "id": 42},
                                                 "from": {"id": 42}, "text": "/ig_error_log"},
                                                42, client, inbox=inbox))
                self.assertIn("Chưa có đơn lỗi", reply_to({"chat": {"type": "private", "id": 43},
                                                           "from": {"id": 43}, "text": "/ig_error_log"},
                                                          43, client, inbox=inbox))
            finally:
                manager.stop_all()
                inbox.close()

    def test_field_exception_log_contains_stage_status_identity_and_route(self):
        calls = []

        class IGHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(("GET", self.path))
                data = (
                    '["DTSGInitialData",[],{"token":"dtsg_live"}]'
                    '["LSD",[],{"token":"lsd_live"}]'
                    '"actorID":"999"'
                    '"profile_id":"987654321"'
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                calls.append(("POST", self.path))
                data = json.dumps({"errors": [{"message": "A server error field_exception occurred."}]}).encode()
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
                ig = InstagramWebClient(cookie="sessionid=COOKIE_SECRET; csrftoken=tok; ds_user_id=999")
                res = ig.follow_target("https://www.instagram.com/quannampro/")
                self.assertFalse(res["ok"])
                self.assertTrue(res["field_exception"])
                trace = OrderTrace(43, "ig_b", session="U43-run", api_token="prsa_KEY_TWO")
                trace.set_order(4598383, "follow", "quannampro")
                trace.stage("pickup", ok=True, status=200, elapsed=0.1)
                # Copy the real engine diagnostic under each HTTP stage.
                trace.stage("ig_context", ok=True, status=200, code="ok", elapsed=0.2)
                trace.stage("ig_action", ok=False, status=ig.diagnostic["http_status"],
                            code=ig.diagnostic["error_code"], detail=res["error"], elapsed=0.3)
                trace.identity = ig.diagnostic["identity"]
                notices = []
                with patch("builtins.print"):
                    message = emit_order_failure(trace, show_details=True, notify=notices.append)
                self.assertEqual(ig.diagnostic["stage"], "ig_action")
                self.assertEqual(ig.diagnostic["error_code"], "field_exception")
                self.assertEqual(ig.diagnostic["identity"], "khớp")
                self.assertIn("Instagram · gửi thao tác GraphQL: LỖI (HTTP 200, field_exception", message)
                self.assertIn("Danh tính IG (ds_user_id vs actorID): khớp", message)
                self.assertIn("Điểm dừng: Instagram · gửi thao tác GraphQL — field_exception", message)
                self.assertEqual(notices, [message])
                self.assertNotIn("COOKIE_SECRET", message)
                ig.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_concurrent_sessions_emit_separate_detailed_logs(self):
        manager = InstagramWorkerManager()
        logged = {uid: Event() for uid in (42, 43)}
        notices = {uid: [] for uid in (42, 43)}
        clients = {}
        igs = {}

        for uid in (42, 43):
            client = clients[uid] = Mock(spec=PRSocialClient)
            client.api_token = f"prsa_KEY_{uid}"
            client.get_instagram_limits.return_value = {"accounts": []}
            client.get_services.return_value = {"services": [
                {"platform": "instagram", "action": "follow", "service_id": 1, "available": 10},
            ]}
            client.get_order.return_value = {"response": {
                "id": 1000 + uid, "url": "https://www.instagram.com/target/", "action": "follow",
            }}
            client.check_order.return_value = {"ok": True}
            client.ignore_order.return_value = {"ok": True}
            ig = igs[uid] = Mock(spec=InstagramWebClient)
            ig.cookie = f"sessionid=COOKIE_{uid}; ds_user_id={uid}"
            ig.diagnostic = {"stage": "ig_action", "http_status": 200,
                             "error_code": "field_exception" if uid == 43 else "rate_limited",
                             "actor_id": str(uid), "identity": "khớp"}
            ig.execute_action.return_value = {
                "ok": False, "field_exception": uid == 43, "rate_limited": uid == 42,
                "error": "A server error field_exception occurred." if uid == 43 else "Instagram giới hạn tốc độ Follow (429).",
            }

        with TemporaryDirectory() as directory:
            inbox = UpdateQueue(Path(directory) / "queue.sqlite3")
            try:
                for uid in (42, 43):
                    account = f"ig_{uid}"
                    inbox.set_order_log_display(uid, True)
                    inbox.save_instagram_accounts(uid, [{
                        "username": account, "cookie": igs[uid].cookie,
                        "proxy": "" if uid == 42 else "http://user:PASS@10.1.2.3:8080",
                    }])
                    state = inbox.instagram_queue(uid)
                    state.update(accounts=[account], mode="follow")
                    inbox.save_instagram_queue(uid, state)

                    def notify(text, uid=uid):
                        notices[uid].append(text)
                        if "Log đơn lỗi" in text:
                            logged[uid].set()

                    manager.start(uid, clients[uid], None, inbox, notify, max_orders=1,
                                  ig_client_factory=lambda uid=uid, **_: igs[uid])
                self.assertTrue(all(event.wait(5) for event in logged.values()), notices)
                for uid in (42, 43):
                    detail = [t for t in notices[uid] if "Log đơn lỗi" in t]
                    self.assertEqual(len(detail), 1)
                    self.assertIn(f"#{1000 + uid}", detail[0])
                    self.assertIn(f"@ig_{uid}", detail[0])
                    self.assertIn("Điểm dừng: Instagram · gửi thao tác GraphQL", detail[0])
                    self.assertNotIn("PASS", detail[0])
                    self.assertNotIn("10.1.2.3", detail[0])
                    self.assertNotIn(f"COOKIE_{uid}", detail[0])
                    self.assertEqual(len(ORDER_LOG.recent(uid)), 1)
                self.assertEqual(ORDER_LOG.recent(42)[0]["route"], "direct")
                self.assertNotEqual(ORDER_LOG.recent(43)[0]["route"], "direct")
                self.assertNotEqual(ORDER_LOG.recent(42)[0]["key"], ORDER_LOG.recent(43)[0]["key"])
                self.assertEqual(ORDER_LOG.recent(42)[0]["error_code"], "rate_limited")
                self.assertEqual(ORDER_LOG.recent(43)[0]["error_code"], "field_exception")
            finally:
                manager.stop_all()
                inbox.close()


if __name__ == "__main__":
    unittest.main()
