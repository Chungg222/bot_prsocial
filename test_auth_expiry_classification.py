"""Regression: Like login challenges must be classified as auth_expired, not normal errors."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import execute_ig_order


class AuthExpiryClassification(unittest.TestCase):
    def test_like_http_error_flags_login_and_rate_limit(self):
        login = SimpleNamespace(status_code=302, headers={"Location": "/accounts/login/"}, url="https://www.instagram.com/p/abc/")
        err = InstagramWebClient._like_http_error(login, "mở bài viết")
        self.assertTrue(err["auth_expired"])
        self.assertEqual(err["error_code"], "auth_expired")

        limited = SimpleNamespace(status_code=429, headers={}, url="https://www.instagram.com/api/graphql")
        err = InstagramWebClient._like_http_error(limited, "gửi Like qua GraphQL")
        self.assertTrue(err["rate_limited"])
        self.assertEqual(err["error_code"], "rate_limited")

    def test_like_post_login_redirect_is_auth_expired_and_clears_session(self):
        client = InstagramWebClient("sessionid=fixture; csrftoken=fixture; ds_user_id=80721924460")
        client._session_tokens = {"fb_dtsg": "cached"}
        redirect = SimpleNamespace(status_code=302, headers={"Location": "/accounts/login/"}, url="https://www.instagram.com/p/abc/")
        with patch.object(client.session, "get", return_value=redirect):
            result = client.like_post("https://www.instagram.com/p/abc/")
        self.assertTrue(result["auth_expired"])
        self.assertEqual(result["error_code"], "auth_expired")
        self.assertEqual(client._session_tokens, {})
        client.close()

    def test_like_graphql_login_redirect_is_auth_expired_and_clears_session(self):
        client = InstagramWebClient("sessionid=fixture; csrftoken=fixture; ds_user_id=80721924460")
        client._session_tokens = {"fb_dtsg": "cached"}
        page = SimpleNamespace(status_code=200, url="https://www.instagram.com/p/abc/", text="", headers={})
        redirect = SimpleNamespace(status_code=302, headers={"Location": "/accounts/login/"}, url="https://www.instagram.com/api/graphql")
        with patch.object(client.session, "get", return_value=page), \
                patch.object(client, "_find_post_media", return_value={"organic_tracking_token": "t"}), \
                patch.object(client, "_graphql_tokens", return_value={
                    "fb_dtsg": "d", "lsd": "l", "csrftoken": "c", "nonce": "n", "actor_id": "80721924460",
                    "hs": "1", "hsi": "2", "spin_r": "3", "spin_b": "4", "spin_t": "5", "jazoest": "22",
                }), \
                patch.object(client.session, "post", return_value=redirect):
            result = client.like_post("https://www.instagram.com/p/abc/")
        self.assertTrue(result["auth_expired"])
        self.assertEqual(result["error_code"], "auth_expired")
        self.assertEqual(client._session_tokens, {})
        client.close()

    def test_worker_maps_like_auth_expired_to_paused_session(self):
        ig_client = Mock()
        ig_client.cookie = "sessionid=fixture"
        ig_client.execute_action.return_value = {
            "ok": False, "auth_expired": True, "error_code": "auth_expired",
            "error": "Cookie Instagram bị từ chối hoặc cần xác minh đăng nhập.",
        }
        inbox = Mock()
        inbox.get_instagram_account.return_value = {"cookie": "sessionid=fixture", "proxy": ""}
        inbox.update_instagram_session.return_value = True
        inbox.save_instagram_report.return_value = None
        inbox.finish_instagram_report.return_value = None
        client = Mock()
        client.api_token = "fixture"
        client.ignore_order.return_value = {"ok": True}
        order = {"id": 4667817, "action": "like", "url": "https://www.instagram.com/p/abc/"}
        with patch("ig_worker._make_ig_client", return_value=ig_client):
            res = execute_ig_order(client, inbox, 42, order, "chungdayy_07")
        self.assertEqual(res["outcome"], "auth_expired")
        ig_client.execute_action.assert_called_once_with("like", order["url"])
        inbox.update_instagram_session.assert_called_once_with(
            42, {"cookie": "sessionid=fixture", "proxy": ""}, "", "auth_expired",
            "Cookie Instagram bị từ chối hoặc cần xác minh đăng nhập.",
        )
        client.ignore_order.assert_called_once_with(4667817, "chungdayy_07")


if __name__ == "__main__":
    unittest.main()
