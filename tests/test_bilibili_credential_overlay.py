# -*- coding: utf-8 -*-

import unittest

from config import credential_overlay_from_auth_data


class TestBilibiliCredentialOverlay(unittest.TestCase):
    def test_orphan_ac_time_value_without_sessdata_is_ignored(self):
        overlay = credential_overlay_from_auth_data(
            {
                "ac_time_value": "from-json-orphan",
                "refresh_token": "from-json-orphan",
                "qr_last_notify_ts": 1792654715.0,
                "qr_login_ts": 1792654715.0,
            }
        )
        self.assertEqual(overlay, {})

    def test_complete_bundle_with_sessdata_is_kept(self):
        data = {
            "SESSDATA": "sess-from-json",
            "bili_jct": "jct-from-json",
            "ac_time_value": "ac-from-json",
            "qr_last_notify_ts": 1.0,
        }
        overlay = credential_overlay_from_auth_data(data)
        self.assertEqual(overlay["SESSDATA"], "sess-from-json")
        self.assertEqual(overlay["ac_time_value"], "ac-from-json")

    def test_empty_auth_data_is_ignored(self):
        self.assertEqual(credential_overlay_from_auth_data({}), {})
        self.assertEqual(credential_overlay_from_auth_data({"SESSDATA": ""}), {})
