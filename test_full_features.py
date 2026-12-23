"""Bổ sung kiểm thử Follow IG, chế độ Hỗn hợp, Proxy và menu tinh gọn."""

import json
import threading
import urllib.parse
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient, parse_proxy_for_playwright
from ig_worker import InstagramWorkerManager
from multiuser import UpdateQueue
from prsocial import PRSocialClient
from telegram_bot import reply_to, user_menu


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
                    '"profile_id":"987654321"'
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

    def test_follow_target_handles_not_found_and_rate_limit(self):
        ig = InstagramWebClient(cookie="sessionid=abc; csrftoken=tok; ds_user_id=999")
        ig.session = Mock()
        ig.session.get.return_value = Mock(status_code=404, text="Not Found", url="https://www.instagram.com/ghost/")
        res = ig.follow_target("https://www.instagram.com/ghost/")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("not_found"))

        ig.session.get.return_value = Mock(
            status_code=200, url="https://www.instagram.com/target/",
            text='["DTSGInitialData",[],{"token":"d"}]"profile_id":"123"',
        )
        ig.session.post.return_value = Mock(status_code=429, text="")
        res2 = ig.follow_target("https://www.instagram.com/target/")
        self.assertFalse(res2["ok"])
        self.assertTrue(res2.get("rate_limited"))
        ig.close()


class MixedModeAndProxyTest(unittest.TestCase):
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
        factory_kwargs = []

        fake_ig = Mock(spec=InstagramWebClient)
        fake_ig.cookie = "sessionid=s1; csrftoken=c1"

        def exec_action(_client, _inbox, _uid, order, account, ig_client=None):
            executed.append((order["action"], order["url"], account))
            _client.check_order(order["id"], account)
            return {"ok": True, "outcome": "on_check", "reward": 0.002, "error": ""}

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

                with patch("ig_worker.jitter_delay", return_value=0.05), \
                     patch("ig_worker.execute_ig_order", side_effect=exec_action), \
                     patch("ig_worker._make_ig_client", side_effect=lambda *a, **kw: fake_ig) as make_mock:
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

    def test_camoufox_proxy_disables_geoip_and_uses_proxy(self):
        captured = []

        class FakeCamoufox:
            def __init__(self, **kwargs):
                captured.append(kwargs)

            def __enter__(self):
                return Mock(new_context=Mock(return_value=Mock(
                    add_cookies=Mock(), new_page=Mock(return_value=Mock(set_default_timeout=Mock(), is_closed=Mock(return_value=False)))
                )))

            def __exit__(self, *args):
                return False

        pw_proxy = parse_proxy_for_playwright("https://u:p@1.2.3.4:7131")
        ig = InstagramWebClient(cookie="sessionid=a; csrftoken=b", proxy="https://u:p@1.2.3.4:7131")
        with patch("ig_engine.USING_CAMOUFOX", True), patch("ig_engine.Camoufox", FakeCamoufox):
            ok, err = ig._ensure_camoufox_browser()
        self.assertTrue(ok, err)
        self.assertEqual(captured[0]["proxy"], pw_proxy)
        self.assertFalse(captured[0]["geoip"])
        ig.close()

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
