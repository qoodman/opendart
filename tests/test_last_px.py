import datetime as dt
import sqlite3
import unittest

import float_stock as fs


class Resp:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def stocks(n, start=0):
    return [dict(stockEndType="stock", itemCode=f"{i * 10:06d}", stockName=f"종목{i}", marketValue="1,000", accumulatedTradingValue="5",
                 closePrice=f"{10000 + i:,}", localTradedAt="2026-12-02T15:30:00+09:00") for i in range(start, start + n)]


class Sess:
    """코스피 1쪽에 120종목, 나머지 쪽은 비어 있음"""
    def get(self, url, params=None, headers=None, timeout=0):
        if "KOSPI" in url and params["page"] == 1:
            return Resp({"stocks": stocks(100)})
        if "KOSPI" in url and params["page"] == 2:
            return Resp({"stocks": stocks(30, 100)})
        return Resp({"stocks": []})


class T(unittest.TestCase):
    def test_sync_saves_closes(self):
        fs.time.sleep = lambda s: None
        conn = sqlite3.connect(":memory:")
        n = fs.sync_last_close(conn, session=Sess(), today=dt.date(2026, 12, 3), log=lambda m: None)
        self.assertEqual(n, 130)
        row = conn.execute("SELECT close, date FROM px_last WHERE code='000010'").fetchone()
        self.assertEqual(row, (10001.0, "2026-12-02"))

    def test_too_few_raises(self):
        class Empty:
            def get(self, *a, **k):
                return Resp({"stocks": []})
        with self.assertRaises(RuntimeError):
            fs.sync_last_close(sqlite3.connect(":memory:"), session=Empty(), log=lambda m: None)

    def test_chip(self):
        import dart_web as w
        conn = sqlite3.connect(":memory:")
        fs.ensure_px(conn)
        conn.execute("INSERT INTO px_last VALUES ('005930', 71200, '2026-12-02')")
        w._PX.update(t=0.0, v={})
        h = w.px_chip(conn, "005930")
        self.assertIn("71,200원", h)
        self.assertIn("(12/02)", h)
        self.assertEqual(w.px_chip(conn, "000000"), "")
        self.assertIn("71,200원", w.row_badges(conn, "005930"))


if __name__ == "__main__":
    unittest.main()
