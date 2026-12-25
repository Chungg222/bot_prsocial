"""Offline regressions for the reported identity and error-handling defects."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ig_engine import InstagramWebClient
from ig_worker import _call_pr_stage, execute_ig_order
from multiuser import UpdateQueue
from order_log import OrderTrace
from prsocial import PRSocialAPIError
from telegram_bot import _cookie_status_label, process_users


def response(html="", **kwargs):
    values = dict(status_code=200, text=html, url="https://www.instagram.com/fixture/",
                  cookies={}, headers={})
    values.update(kwargs)
    return Mock(**values)


def follow_html(actor="123"):
    return ('["DTSGInitialData",[],{"token":"SYNTHETIC"}]'
            '"profile_id":"456"' + (f'"actorID":"{actor}"' if actor else ""))


def like_html(actor="123", liked=False, tracking=True):
    media = {"code": "Fixture", "has_liked": liked}
    if tracking:
        media["organic_tracking_token"] = "fixture-only"
    return json.dumps({"actorID": actor, "items": [media]}, separators=(",", ":"))


class IdentitySafetyTests(unittest.TestCase):
    def client(self):
        client = InstagramWebClient("sessionid=fixture; ds_user_id=123; csrftoken=fixture")
        client.close()
        client.session = Mock()
        self.addCleanup(client.close)
        return client

    def test_follow_mismatch_stops_before_mutation(self):
        client = self.client()
        client.session.get.return_value = response(follow_html("999"))
        result = client.follow_target("https://www.instagram.com/fixture/")
        self.assertEqual(result["error_code"], "actor_mismatch")
        self.assertTrue(result["auth_expired"])
        self.assertEqual(client.diagnostic["identity"], "không khớp")
        client.session.post.assert_not_called()

    def test_follow_without_actor_is_not_verified_by_cookie(self):
        client = self.client()
        client.session.get.return_value = response(follow_html(""))
        result = client.follow_target("https://www.instagram.com/fixture/")
        self.assertEqual(result["error_code"], "actor_unverified")
        client.session.post.assert_not_called()

    def test_conflicting_actor_fields_are_ambiguous(self):
        client = self.client()
        client.session.get.return_value = response(follow_html() + '"NON_FACEBOOK_USER_ID":"999"')
        result = client.follow_target("https://www.instagram.com/fixture/")
        self.assertEqual(result["error_code"], "actor_unverified")
        client.session.post.assert_not_called()

    def test_like_mismatch_cannot_be_reported_already_liked(self):
        client = self.client()
        client.session.get.return_value = response(like_html("999", liked=True))
        with patch.object(client, "_find_post_media", return_value={"has_liked": True}):
            result = client.like_post("https://www.instagram.com/p/Fixture/")
        self.assertEqual(result["error_code"], "actor_mismatch")
        self.assertFalse(result["ok"])
        client.session.post.assert_not_called()

    def test_like_missing_data_has_own_diagnostic(self):
        client = self.client()
        client.session.get.return_value = response(like_html(tracking=False))
        with patch.object(client, "_find_post_media", return_value={}):
            result = client.like_post("https://www.instagram.com/p/Fixture/")
        self.assertEqual(result["error_code"], "missing_like_data")
        self.assertEqual(client.diagnostic["error_code"], "missing_like_data")
        client.session.post.assert_not_called()

    def test_like_rate_limit_and_auth_rejection_are_typed(self):
        for status, location, flag in [(429, "", "rate_limited"), (302, "/accounts/login/", "auth_expired")]:
            with self.subTest(flag=flag):
                client = self.client()
                client.session.get.return_value = response(status_code=status, headers={"Location": location})
                result = client.like_post("https://www.instagram.com/p/Fixture/")
                self.assertTrue(result[flag])
                client.session.post.assert_not_called()

    def test_cookie_update_conflict_quarantines_transport(self):
        client = self.client()
        client.session.get.return_value = response(follow_html(), cookies={"ds_user_id":"999"})
        result = client.follow_target("https://www.instagram.com/fixture/")
        self.assertEqual(result["error_code"], "actor_mismatch")
        client.session.post.assert_not_called()
        self.assertEqual(client.get_logged_in_uid(), "123")
        result = client.follow_target("https://www.instagram.com/fixture/")
        self.assertEqual(result["error_code"], "actor_mismatch")
        client.session.get.assert_called_once()

    def test_explicit_new_cookie_resets_jar_and_cached_metadata(self):
        client = self.client()
        previous = client.session
        replacement = Mock()
        client._identity_conflict = "actor_mismatch"
        client._session_tokens = {"old": "synthetic"}
        client._uid_cache["old"] = "42"
        with patch.object(client, "_create_session", return_value=replacement):
            client.set_cookie("sessionid=new-fixture; ds_user_id=456")
        previous.close.assert_called_once()
        self.assertIs(client.session, replacement)
        self.assertEqual(client._identity_conflict, "")
        self.assertEqual(client._session_tokens, {})
        self.assertEqual(client._uid_cache, {})

    def test_identity_mismatch_quarantines_only_owner(self):
        with TemporaryDirectory() as temp:
            inbox = UpdateQueue(Path(temp) / "queue.sqlite3")
            self.addCleanup(inbox.close)
            for owner in (42, 43):
                inbox.save_instagram_accounts(owner, [{"username": f"fixture_{owner}",
                   "cookie": f"sessionid=synthetic_{owner}; ds_user_id={owner}"}])
            ig = Mock()
            ig.execute_action.return_value = {"ok":False, "error_code":"actor_mismatch",
                 "auth_expired":True, "error":"Danh tính không khớp"}
            pr = Mock()
            pr.ignore_order.return_value = {"ok": True}
            result = execute_ig_order(pr, inbox, 42, {"id":1, "action":"follow",
                "url":"https://www.instagram.com/fixture/"}, "fixture_42",
                ig_client_factory=lambda **kwargs: ig)
            self.assertEqual(result["outcome"], "auth_expired")
            self.assertEqual(inbox.get_instagram_account(42, "fixture_42")["status"], "auth_expired")
            self.assertEqual(inbox.get_instagram_account(43, "fixture_43")["status"], "ok")
            pr.check_order.assert_not_called()

    def test_provider_error_log_uses_safe_limit_and_wait(self):
        trace = OrderTrace(42, "fixture")
        request = Mock(side_effect=PRSocialAPIError("account_limit", status_code=200,
            retry_after=90, data={"limit":"hour","detail":"sessionid=DO_NOT_LOG"}))
        with self.assertRaises(PRSocialAPIError):
            _call_pr_stage(trace, "pickup", request)
        stage = trace.stages["pickup"]
        self.assertEqual(stage["status"], 200)
        self.assertIn("hạn mức=hour", stage["detail"])
        self.assertIn("chờ=90s", stage["detail"])
        self.assertNotIn("DO_NOT_LOG", stage["detail"])

    def test_cookie_label_does_not_claim_live_verification(self):
        self.assertNotIn("Cookie OK", _cookie_status_label({"cookie":"fixture","status":"ok"}))

    def test_notify_failure_does_not_abort_worker(self):
        inbox = Mock()
        inbox.take.side_effect = [(1, 42, {}), None]
        with patch("telegram_bot.send_reply", side_effect=RuntimeError("delivery failure")):
            process_users(inbox, "dummy", {})
        inbox.finish.assert_called_once_with(1, 42)


if __name__ == "__main__":
    unittest.main()
