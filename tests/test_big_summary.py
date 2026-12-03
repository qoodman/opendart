import unittest

import big_summary as bs
import sec_13f as sf


def fut(streak, s20_f, s5=(0, 0)):
    return dict(streak=streak, s20=dict(foreign=s20_f, inst=0, personal=0), s5=dict(foreign=s5[0], inst=s5[1], personal=0))


class T(unittest.TestCase):
    def test_streak_and_divergence(self):
        out = bs.fund_flow_signals({"FUT": fut(-4, -5000), "KOSPI": dict(s20=dict(foreign=3000, inst=0, personal=0))})
        texts = [t for _, t in out]
        self.assertTrue(any("4일 연속 순매도" in t for t in texts))
        self.assertTrue(any("엇갈려요" in t for t in texts))
        self.assertEqual(bs.fund_flow_signals({"FUT": fut(2, 100), "KOSPI": dict(s20=dict(foreign=50, inst=0, personal=0))}), [])
        self.assertEqual(bs.fund_flow_signals(None), [])

    def test_cot_extremes(self):
        cot = [("a", "S&P500 E-mini", "g", dict(pct=5, n=100)), ("b", "VIX", "g", dict(pct=95, n=100)), ("c", "엔", "g", dict(pct=3, n=10)), ("d", "유로", "g", dict(pct=50, n=100))]
        out = bs.cot_signals(cot)
        self.assertEqual([t for t, _ in out], ["down", "up"])
        self.assertIn("S&P500 E-mini", out[0][1])
        self.assertNotIn("엔", out[0][1])             # 표본이 짧으면 제외

    def test_cta_flip_and_cut(self):
        rows = [("코스피", dict(exposure=-0.3, d20=-0.6)), ("나스닥", dict(exposure=0.9, d20=-0.5)), ("닛케이", dict(exposure=0.5, d20=0.1)), ("DAX", None)]
        out = dict((t, x) for t, x in bs.cta_signals(rows))
        self.assertIn("코스피(숏으로)", out["info"])
        self.assertIn("나스닥", out["down"])
        self.assertNotIn("닛케이", str(out))

    def test_f13_signal(self):
        def fund(l):
            return dict(label=l, cmp=dict(rows=[dict(cusip="X", issuer="X사", pc="", value=1.0, kind="신규")], gone=[]))
        out = bs.f13_signals([fund("A"), fund("B"), fund("C")])
        self.assertEqual(out[0][0], "up")
        self.assertEqual(bs.f13_signals([fund("A"), fund("B")]), [])

    def test_korea_related(self):
        def r(issuer, v, kind="유지", pc=""):
            return dict(cusip=issuer, issuer=issuer, pc=pc, value=v, kind=kind)
        data = [dict(label="A", cmp=dict(rows=[r("ISHARES INC MSCI SOUTH KOREA", 100.0, "증가"), r("COUPANG INC", 50.0), r("APPLE INC", 999.0), r("KT CORP", 5.0, pc="PUT")], gone=[])),
                dict(label="B", cmp=dict(rows=[r("COUPANG INC", 70.0, "신규"), r("KTM AG", 1.0)], gone=[]))]
        out = sf.korea_related(data)
        self.assertEqual([d["name"] for d in out], ["쿠팡", "ISHARES INC MSCI SOUTH KOREA"])
        self.assertEqual(out[0]["total"], 120.0)
        self.assertEqual(len(out[0]["funds"]), 2)


if __name__ == "__main__":
    unittest.main()
