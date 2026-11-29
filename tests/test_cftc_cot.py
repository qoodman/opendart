import sqlite3
import unittest

import cftc_cot as cc


class Resp:
    status_code = 200

    def __init__(self, rows):
        self._r = rows

    def json(self):
        return self._r


class Sess:
    def __init__(self, rows):
        self.rows = rows

    def get(self, url, params=None, headers=None, timeout=0):
        return Resp(self.rows)


def row(date, code, ll, ls):
    return {"report_date_as_yyyy_mm_dd": date + "T00:00:00.000", "cftc_contract_market_code": code, "lev_money_positions_long": str(ll),
            "lev_money_positions_short": str(ls), "asset_mgr_positions_long": "10", "asset_mgr_positions_short": "4", "open_interest_all": "1000"}


class T(unittest.TestCase):
    def test_parse(self):
        v = cc.parse_row(row("2026-11-24", "13874A", 300, 500))
        self.assertEqual(v[:4], ("2026-11-24", "13874A", 300.0, 500.0))
        self.assertIsNone(cc.parse_row({"report_date_as_yyyy_mm_dd": "2026-11-24"}))

    def test_run_and_summary(self):
        conn = sqlite3.connect(":memory:")
        rows = [row(f"2026-11-{d:02d}", "13874A", 100 + d, 200) for d in (3, 10, 17, 24)]
        self.assertEqual(cc.run(conn, log=lambda m: None, session=Sess(rows)), 4)
        out = cc.load(conn)
        self.assertEqual(out[0][1], "S&P500 E-mini")
        sm = out[0][3]
        self.assertEqual(sm["lev_net"], 124 - 200)
        self.assertEqual(sm["d1"], 7)
        self.assertEqual(sm["pct"], 100.0)
        self.assertAlmostEqual(sm["pct_oi"], -7.6)

    def test_empty_raises(self):
        with self.assertRaises(RuntimeError):
            cc.run(sqlite3.connect(":memory:"), log=lambda m: None, session=Sess([{"x": 1}]))

    def test_percentile(self):
        self.assertEqual(cc.percentile([1, 2, 3, 4], 2), 50.0)
        self.assertIsNone(cc.percentile([], 1))


if __name__ == "__main__":
    unittest.main()
