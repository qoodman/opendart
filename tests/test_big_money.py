import datetime as dt
import sqlite3
import unittest

import big_money as bm


class FakeResp:
    def __init__(self, js, code=200):
        self._js, self.status_code = js, code

    def json(self):
        return self._js


class FakeSession:
    """휴장일(2026-11-26 목)에는 직전 거래일 값이 온다고 가정"""
    def get(self, url, params=None, headers=None, timeout=0):
        want = params["bizdate"]
        biz = "20261125" if want == "20261126" else want
        return FakeResp(dict(bizdate=biz, personalValue="-1,143", foreignValue="+3,455", institutionalValue="-3,182"))


class T(unittest.TestCase):
    def test_num_parse(self):
        self.assertEqual(bm.num("+10,461"), 10461.0)
        self.assertEqual(bm.num("-880"), -880.0)
        self.assertIsNone(bm.num("-"))

    def test_holiday_is_skipped(self):
        self.assertIsNone(bm.parse(dict(bizdate="20261125", foreignValue="1"), "20261126"))
        self.assertEqual(bm.parse(dict(bizdate="20261125", personalValue="1", foreignValue="2", institutionalValue="3"), "20261125"), (1.0, 2.0, 3.0))

    def test_run_and_summarize(self):
        conn = sqlite3.connect(":memory:")
        n = bm.run(conn, days=9, today=dt.date(2026, 12, 3), log=lambda m: None, session=FakeSession(), sleep=0)
        self.assertGreater(n, 0)
        skipped = [d for (d,) in conn.execute("SELECT date FROM big_skip")]
        self.assertIn("2026-11-26", skipped)
        sm = bm.load(conn)["FUT"]
        self.assertEqual(sm["streak"], sm["n"])
        self.assertAlmostEqual(sm["s5"]["foreign"], 3455 * min(5, sm["n"]))

    def test_streak_negative(self):
        rows = [("d1", 0, 5, 0), ("d2", 0, -1, 0), ("d3", 0, -2, 0)]
        self.assertEqual(bm.summarize(rows)["streak"], -2)


if __name__ == "__main__":
    unittest.main()
