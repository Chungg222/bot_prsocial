"""Regression: transient context failures must not freeze accounts for 15 minutes."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import execute_ig_order

POST_URL = "https://www.instagram.com/p/ByD5ad-oraQ/"


class LikeContextResilience(unittest.TestCase):
    def setUp(self):
        self.client = InstagramWebClient("sessionid=fixture; csrftoken=fixture; ds_user_id=80721924460")
        self.client._session_tokens = {"fb_dtsg": "cached"}

    def tearDown(self):
        self.client.close()

    def test_context_read_timeout_is_network_error(self):
        with patch.object(self.client.session, "get", side_effect=TimeoutError("ReadTimeout")):
            result = self.client.like_post(POST_URL)
        self.assertTrue(result["network_error"])
        self.assertEqual(result["error_code"], "network_error")
        self.assertFalse(result.get("auth_expired"))

    def test_http_200_without_like_data_is_missing_like_data(self):
        page = SimpleNamespace(status_code=200, url=POST_URL, text="<html><title>Instagram</title></html>", headers={})
        with patch.object(self.client.session, "get", return_value=page):
            result = self.client.like_post(POST_URL)
        self.assertTrue(result["missing_like_data"])
        self.assertEqual(result["error_code"], "missing_like_data")
        self.assertFalse(result.get("auth_expired"))
        self.assertEqual(self.client.diagnostic["error_code"], "missing_like_data")

    def test_http_200_login_title_is_auth_expired(self):
        page = SimpleNamespace(status_code=200, url=POST_URL,
                               text="<html><title>Đăng nhập • Instagram</title></html>", headers={})
        with patch.object(self.client.session, "get", return_value=page):
            result = self.client.like_post(POST_URL)
        self.assertTrue(result["auth_expired"])
        self.assertEqual(result["error_code"], "auth_expired")
        self.assertEqual(self.client._session_tokens, {})

    def test_follow_context_timeout_is_network_error(self):
        with patch.object(self.client.session, "get", side_effect=TimeoutError("ReadTimeout")):
            result = self.client.follow_target("chungdayy_07")
        self.assertTrue(result["network_error"])
        self.assertEqual(result["error_code"], "network_error")

    def test_worker_keeps_cookie_on_network_error(self):
        ig_client = Mock()
        ig_client.cookie = "sessionid=fixture"
        ig_client.execute_action.return_value = {
            "ok": False, "network_error": True, "error_code": "network_error",
            "error": "Lỗi kết nối khi mở bài Instagram (ReadTimeout).",
        }
        inbox = Mock()
        acc = {"cookie": "sessionid=fixture", "proxy": ""}
        inbox.get_instagram_account.return_value = acc
        client = Mock()
        client.api_token = "fixture"
        client.ignore_order.return_value = {"ok": True}
        order = {"id": 4786089, "action": "like", "url": POST_URL}
        with patch("ig_worker._make_ig_client", return_value=ig_client):
            res = execute_ig_order(client, inbox, 42, order, "cetuspro22")
        self.assertEqual(res["outcome"], "network_error")
        inbox.update_instagram_session.assert_not_called()
        client.ignore_order.assert_called_once_with(4786089, "cetuspro22")


if __name__ == "__main__":
    unittest.main()
