"""Regression: unresolved Follow target must not freeze the account for 15 minutes."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import execute_ig_order

PROFILE_URL = "https://www.instagram.com/antonio_.noronha/"


class FollowTargetResilience(unittest.TestCase):
    def setUp(self):
        self.client = InstagramWebClient("sessionid=fixture; csrftoken=fixture; ds_user_id=80721924460")
        self.page = SimpleNamespace(status_code=200, url=PROFILE_URL,
                                    text="<html><title>Instagram</title></html>", headers={})

    def tearDown(self):
        self.client.close()

    def _resolve(self, status):
        def fake_lookup(username, referer):
            self.client._uid_status = status
            return ""
        with patch.object(self.client.session, "get", return_value=self.page), \
                patch.object(self.client, "_lookup_user_id_fast", side_effect=fake_lookup):
            return self.client.follow_target("antonio_.noronha")

    def test_web_profile_info_404_is_not_found(self):
        result = self._resolve(404)
        self.assertTrue(result["not_found"])
        self.assertFalse(result.get("missing_target_id"))
        self.assertEqual(self.client.diagnostic["error_code"], "target_unavailable")

    def test_unresolved_target_is_short_cooldown_code(self):
        result = self._resolve(200)
        self.assertTrue(result["missing_target_id"])
        self.assertEqual(result["error_code"], "missing_target_id")
        self.assertFalse(result.get("auth_expired"))

    def test_web_profile_info_429_is_rate_limited(self):
        result = self._resolve(429)
        self.assertTrue(result["rate_limited"])
        self.assertEqual(self.client.diagnostic["error_code"], "rate_limited")

    def test_worker_keeps_cookie_on_missing_target_id(self):
        ig_client = Mock()
        ig_client.cookie = "sessionid=fixture"
        ig_client.execute_action.return_value = {
            "ok": False, "missing_target_id": True, "error_code": "missing_target_id",
            "error": "Không lấy được user_id của @antonio_.noronha.",
        }
        inbox = Mock()
        inbox.get_instagram_account.return_value = {"cookie": "sessionid=fixture", "proxy": ""}
        client = Mock()
        client.api_token = "fixture"
        client.ignore_order.return_value = {"ok": True}
        order = {"id": 4439653, "action": "follow", "url": PROFILE_URL}
        with patch("ig_worker._make_ig_client", return_value=ig_client):
            res = execute_ig_order(client, inbox, 42, order, "chungdayy_07")
        self.assertEqual(res["outcome"], "missing_target_id")
        inbox.update_instagram_session.assert_not_called()
        client.ignore_order.assert_called_once_with(4439653, "chungdayy_07")


if __name__ == "__main__":
    unittest.main()
