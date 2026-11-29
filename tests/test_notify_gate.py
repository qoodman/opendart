import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path

import dart_server as ds


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = Path(self.d) / "c.json"
        for k in ("DART_NOTIFY_QUIET", "DART_NOTIFY_DAILY_MAX"):
            os.environ.pop(k, None)

    def tearDown(self):
        for k in ("DART_NOTIFY_QUIET", "DART_NOTIFY_DAILY_MAX"):
            os.environ.pop(k, None)

    def test_parse_quiet(self):
        self.assertEqual(ds.parse_quiet("23-7"), (23, 7))
        self.assertEqual(ds.parse_quiet(" 22 ~ 6 "), (22, 6))
        self.assertIsNone(ds.parse_quiet(""))
        self.assertIsNone(ds.parse_quiet("abc"))
        self.assertIsNone(ds.parse_quiet("5-5"))

    def test_in_quiet_across_midnight(self):
        q = (23, 7)
        self.assertTrue(ds.in_quiet(23, q) and ds.in_quiet(2, q) and ds.in_quiet(6, q))
        self.assertFalse(ds.in_quiet(7, q) or ds.in_quiet(12, q) or ds.in_quiet(22, q))
        self.assertFalse(ds.in_quiet(3, None))

    def test_quiet_blocks_but_test_alert_passes(self):
        os.environ["DART_NOTIFY_QUIET"] = "23-7"
        night = dt.datetime(2026, 11, 29, 2, 0)
        self.assertEqual(ds.notify_gate("지분분쟁 1건", now=night, state_path=self.p), (False, "조용한 시간"))
        self.assertTrue(ds.notify_gate("DART 알림 시험", now=night, state_path=self.p)[0])

    def test_daily_cap_and_single_warning(self):
        os.environ["DART_NOTIFY_DAILY_MAX"] = "2"
        t = dt.datetime(2026, 11, 29, 12, 0)
        res = [ds.notify_gate("x", now=t, state_path=self.p) for _ in range(5)]
        self.assertEqual(res, [(True, ""), (True, ""), (True, "한도 안내"), (False, "하루 한도"), (False, "하루 한도")])
        nxt = dt.datetime(2026, 11, 30, 9, 0)                 # 다음 날은 다시 시작
        self.assertEqual(ds.notify_gate("x", now=nxt, state_path=self.p), (True, ""))

    def test_default_is_unlimited(self):
        t = dt.datetime(2026, 11, 29, 12, 0)
        self.assertTrue(all(ds.notify_gate("x", now=t, state_path=self.p)[0] for _ in range(50)))

    def test_cap_zero_is_unlimited(self):
        os.environ["DART_NOTIFY_DAILY_MAX"] = "0"
        t = dt.datetime(2026, 11, 29, 12, 0)
        self.assertTrue(all(ds.notify_gate("x", now=t, state_path=self.p)[0] for _ in range(30)))


if __name__ == "__main__":
    unittest.main()
