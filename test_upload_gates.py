#!/usr/bin/env python3
"""Guards the rule that makes this pipeline safe to run on a full disk:
a local video is only ever deleted once every remote it goes to has a
verified copy — Baidu alone while videos skip Drive, both when they don't."""
import unittest

import upload_and_clean_videos as u


class DualMode(unittest.TestCase):
    """Rules when videos go to Drive too (VIDEOS_TO_GDRIVE = True)."""
    def setUp(self):
        self._flag = u.VIDEOS_TO_GDRIVE
        u.VIDEOS_TO_GDRIVE = True

    def tearDown(self):
        u.VIDEOS_TO_GDRIVE = self._flag


class BaiduOnlyMode(unittest.TestCase):
    def setUp(self):
        self._flag = u.VIDEOS_TO_GDRIVE
        u.VIDEOS_TO_GDRIVE = False

    def tearDown(self):
        u.VIDEOS_TO_GDRIVE = self._flag


class SafeToDeleteLocal(DualMode):
    def test_both_remotes_verified(self):
        self.assertTrue(u.safe_to_delete_local({'uploaded': True, 'gdrive_uploaded': True}))

    def test_baidu_only(self):
        self.assertFalse(u.safe_to_delete_local({'uploaded': True, 'gdrive_uploaded': False}))

    def test_gdrive_only(self):
        self.assertFalse(u.safe_to_delete_local({'uploaded': False, 'gdrive_uploaded': True}))

    def test_neither(self):
        self.assertFalse(u.safe_to_delete_local({}))

    def test_legacy_item_without_gdrive_field_is_not_deletable(self):
        """Pre-Drive items say uploaded=True and nothing about Drive. Those
        still on disk must wait for Drive, not be deleted on the old rule."""
        self.assertFalse(u.safe_to_delete_local({'uploaded': True}))


class NeedsWork(DualMode):
    def test_pending_when_only_baidu_done(self):
        self.assertTrue(u.needs_work({'downloaded': True, 'uploaded': True}))

    def test_pending_when_only_gdrive_done(self):
        self.assertTrue(u.needs_work({'downloaded': True, 'gdrive_uploaded': True}))

    def test_not_pending_when_both_done(self):
        self.assertFalse(u.needs_work({'downloaded': True, 'uploaded': True, 'gdrive_uploaded': True}))

    def test_not_pending_when_never_downloaded(self):
        self.assertFalse(u.needs_work({'downloaded': False, 'note': 'no_m3u8'}))


class BaiduOnly(BaiduOnlyMode):
    """The Drive account is the 15 GB free tier; ~100 GB of video can't live there."""
    def test_baidu_verified_is_enough_to_delete(self):
        self.assertTrue(u.safe_to_delete_local({'uploaded': True}))

    def test_still_never_deleted_before_baidu(self):
        self.assertFalse(u.safe_to_delete_local({'gdrive_uploaded': True}))
        self.assertFalse(u.safe_to_delete_local({}))

    def test_no_drive_work_owed(self):
        self.assertFalse(u.needs_work({'downloaded': True, 'uploaded': True}))

    def test_baidu_still_owed(self):
        self.assertTrue(u.needs_work({'downloaded': True}))

    def test_default_is_baidu_only(self):
        self.assertFalse(self._flag)


if __name__ == '__main__':
    unittest.main()
