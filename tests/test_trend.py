import datetime as dt
import sqlite3
import unittest

import keyword_trend as kt
import theme_flow as tf

TODAY = dt.date(2026, 12, 3)


def day(n):
    return (TODAY - dt.timedelta(days=n)).isoformat()


class Keywords(unittest.TestCase):
    def test_tokens(self):
        t = kt.tokens("휴머노이드 로봇 시장에서 HBM4 수요 확대 : 삼성전자", exclude=frozenset({"삼성전자"}))
        self.assertIn("휴머노이드", t)
        self.assertIn("HBM4", t)
        self.assertIn("로봇", t)
        self.assertNotIn("삼성전자", t)
        self.assertNotIn("시장", t)             # 불용어
        self.assertNotIn("확대", t)

    def test_rising_new_and_fading(self):
        docs = []
        for i in range(60):                           # 기준 구간: 반도체 이야기가 많고 휴머노이드는 없음
            docs.append((day(20 + i), "리포트", f"반도체 업황 점검 {i}"))
            docs.append((day(20 + i), "리포트", f"자동차 부품 {i}"))
        for i in range(12):                           # 최근: 휴머노이드가 새로 등장, 반도체는 줄어듦
            docs.append((day(i), "리포트", f"휴머노이드 로봇 수혜 {i}"))
            docs.append((day(i), "속보", f"휴머노이드 양산 소식 {i}"))
            docs.append((day(i), "리포트", f"자동차 부품 {i}"))
        for i in range(120):                          # 최근 문서가 충분히 다양해야 한 단어가 20%를 넘지 않음
            docs.append((day(i % 14), "리포트", f"잡다한 제목 {i} 금융"))
        a = kt.analyze(docs, today=TODAY)
        words = {r["word"]: r for r in a["rising"]}
        self.assertIn("휴머노이드", words)
        self.assertIsNone(words["휴머노이드"]["rate_x"])       # 기준 구간에 없던 새 단어
        self.assertEqual(words["휴머노이드"]["src"], {"리포트": 12, "속보": 12})
        self.assertTrue(any(r["word"] == "반도체" for r in a["fading"]))
        self.assertNotIn("자동차", words)                      # 꾸준한 단어는 급증이 아님

    def test_too_few_docs(self):
        self.assertEqual(kt.analyze([(day(1), "리포트", "휴머노이드")], today=TODAY)["rising"], [])

    def test_names_excluded(self):
        docs = [(day(i % 10), "리포트", "에코프로 급등 리포트") for i in range(30)] + [(day(30 + i), "리포트", "기타 제목 하나") for i in range(40)]
        self.assertEqual(kt.analyze(docs, names={"에코프로"}, today=TODAY)["rising"], [])


class Themes(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        tf.ensure(self.conn)
        self.conn.execute("CREATE TABLE theme_stocks (no INTEGER, code TEXT, name TEXT)")
        self.conn.execute("CREATE TABLE tv_hist (date TEXT, code TEXT, tv REAL)")

    def test_compound_and_rank(self):
        c = self.conn
        mem = [("A%d" % i) for i in range(6)]
        for code in mem:
            c.execute("INSERT INTO theme_stocks VALUES (1,?,?)", (code, "종목" + code))
        c.execute("INSERT INTO theme_stocks VALUES (2,'B0','종목B0')")
        for i in range(25):
            d = day(25 - i)
            c.execute("INSERT INTO theme_daily VALUES (?,1,'로봇',?,5,1,6)", (d, 1.0))
            c.execute("INSERT INTO theme_daily VALUES (?,2,'식는 중',?,1,5,6)", (d, 1.0 if i < 20 else -2.0))
            big = 10 if i == 24 else 1                         # 마지막 날 로봇 테마 거래대금 폭증
            for code in mem:
                c.execute("INSERT INTO tv_hist VALUES (?,?,?)", (d, code, 100.0 * big))
            c.execute("INSERT INTO tv_hist VALUES (?,'B0',100)", (d,))
            c.execute("INSERT INTO tv_hist VALUES (?,'ZZ',100000)", (d,))
        a = tf.analyze(c)
        by = {t["name"]: t for t in a["themes"]}
        self.assertEqual(a["days"], 25)
        self.assertAlmostEqual(by["로봇"]["mom5"], ((1.01) ** 5 - 1) * 100, places=6)
        self.assertGreater(by["로봇"]["share_x"], 3)
        self.assertEqual(len(by["로봇"]["top"]), 3)
        r = tf.rank(a, min_members=5)
        self.assertEqual(r["rising"][0]["name"], "로봇")

    def test_cooling(self):
        c = self.conn
        for i in range(25):
            d = day(25 - i)
            c.execute("INSERT INTO theme_daily VALUES (?,2,'식는 중',?,1,5,6)", (d, 1.0 if i < 20 else -2.0))
        a = tf.analyze(c)
        self.assertEqual([t["name"] for t in tf.rank(a, min_members=5)["cooling"]], ["식는 중"])

    def test_empty(self):
        self.assertIsNone(tf.analyze(self.conn))


if __name__ == "__main__":
    unittest.main()
