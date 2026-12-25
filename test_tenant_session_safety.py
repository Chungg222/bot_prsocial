"""Tests for local credential ownership and fail-closed refresh (no network)."""
import tempfile
import unittest
from pathlib import Path
from threading import Barrier, Thread

from multiuser import UpdateQueue


class TenantSessionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.inbox = UpdateQueue(Path(self.tmp.name) / 'queue.sqlite3')
        self.addCleanup(self.inbox.close)

    def save(self, owner, cookie):
        self.inbox.save_instagram_accounts(owner, [{'username': 'same_name', 'cookie': cookie}])
        return self.inbox.get_instagram_account(owner, 'same_name')

    def test_foreign_snapshot_cannot_write_even_with_identical_credentials(self):
        cookie = 'sessionid=fixture; ds_user_id=101'
        a = self.save(42, cookie)
        b = self.save(43, cookie)
        self.assertEqual(a['user_id'], 42)
        self.assertEqual(b['user_id'], 43)
        self.assertEqual(self.inbox.list_instagram_accounts(43)[0]['user_id'], 43)
        self.assertFalse(self.inbox.update_instagram_session(43, a, 'sessionid=new; ds_user_id=101', 'ok'))
        self.assertEqual(self.inbox.get_instagram_account(42, 'same_name')['cookie'], cookie)
        self.assertEqual(self.inbox.get_instagram_account(43, 'same_name')['cookie'], cookie)

    def test_mismatched_refresh_is_quarantined_without_storing_foreign_cookie(self):
        cookie = 'sessionid=fixture; ds_user_id=101'
        a = self.save(42, cookie)
        foreign = 'sessionid=foreign; ds_user_id=202'
        self.save(43, foreign)
        self.assertFalse(self.inbox.update_instagram_session(42, a, foreign, 'ok'))
        saved = self.inbox.get_instagram_account(42, 'same_name')
        self.assertEqual(saved['cookie'], cookie)
        self.assertEqual(saved['status'], 'auth_expired')
        self.assertNotIn('foreign', saved['last_error'])
        self.assertEqual(self.inbox.get_instagram_account(43, 'same_name')['cookie'], foreign)

    def test_unverifiable_refresh_is_quarantined_but_stale_snapshot_cannot_quarantine_new_login(self):
        a = self.save(42, 'sessionid=old; ds_user_id=101')
        fresh = self.save(42, 'sessionid=new; ds_user_id=101')
        self.assertFalse(self.inbox.update_instagram_session(42, a, 'sessionid=no_identity', 'ok'))
        self.assertEqual(self.inbox.get_instagram_account(42, 'same_name')['status'], 'ok')
        self.assertFalse(self.inbox.update_instagram_session(42, fresh, 'sessionid=no_identity', 'ok'))
        self.assertEqual(self.inbox.get_instagram_account(42, 'same_name')['status'], 'auth_expired')

    def test_simultaneous_local_refreshes_are_bound_to_owner(self):
        a = self.save(42, 'sessionid=a; ds_user_id=101')
        b = self.save(43, 'sessionid=b; ds_user_id=202')
        barrier = Barrier(2)
        results = {}
        def refresh(owner, rec, foreign):
            barrier.wait(timeout=5)
            results[owner] = self.inbox.update_instagram_session(owner, rec, foreign, 'ok')
        threads = [Thread(target=refresh, args=(42, a, b['cookie'])),
                   Thread(target=refresh, args=(43, b, a['cookie']))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, {42: False, 43: False})
        for owner, snapshot in [(42, a), (43, b)]:
            saved = self.inbox.get_instagram_account(owner, 'same_name')
            self.assertEqual(saved['cookie'], snapshot['cookie'])
            self.assertEqual(saved['status'], 'auth_expired')


if __name__ == '__main__':
    unittest.main()
