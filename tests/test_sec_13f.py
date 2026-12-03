import json
import sqlite3
import unittest

import sec_13f as sf

XML = """<?xml version="1.0"?>
<ns1:informationTable xmlns:ns1="http://www.sec.gov/edgar/document/thirteenf/informationtable">
<ns1:infoTable><ns1:nameOfIssuer>APPLE INC</ns1:nameOfIssuer><ns1:cusip>037833100</ns1:cusip><ns1:value>1000000</ns1:value>
 <ns1:shrsOrPrnAmt><ns1:sshPrnamt>5000</ns1:sshPrnamt><ns1:sshPrnamtType>SH</ns1:sshPrnamtType></ns1:shrsOrPrnAmt></ns1:infoTable>
<ns1:infoTable><ns1:nameOfIssuer>APPLE INC</ns1:nameOfIssuer><ns1:cusip>037833100</ns1:cusip><ns1:value>500000</ns1:value>
 <ns1:shrsOrPrnAmt><ns1:sshPrnamt>2500</ns1:sshPrnamt><ns1:sshPrnamtType>SH</ns1:sshPrnamtType></ns1:shrsOrPrnAmt></ns1:infoTable>
<ns1:infoTable><ns1:nameOfIssuer>TESLA INC</ns1:nameOfIssuer><ns1:cusip>88160R101</ns1:cusip><ns1:value>200000</ns1:value>
 <ns1:shrsOrPrnAmt><ns1:sshPrnamt>800</ns1:sshPrnamt><ns1:sshPrnamtType>SH</ns1:sshPrnamtType></ns1:shrsOrPrnAmt><ns1:putCall>Put</ns1:putCall></ns1:infoTable>
<ns1:infoTable><ns1:nameOfIssuer>SOME BOND</ns1:nameOfIssuer><ns1:cusip>111111111</ns1:cusip><ns1:value>900</ns1:value>
 <ns1:shrsOrPrnAmt><ns1:sshPrnamt>900</ns1:sshPrnamt><ns1:sshPrnamtType>PRN</ns1:sshPrnamtType></ns1:shrsOrPrnAmt></ns1:infoTable>
</ns1:informationTable>"""


class Resp:
    def __init__(self, body, code=200):
        self.status_code, self._b = code, body
        self.content = body if isinstance(body, bytes) else b""

    def json(self):
        return self._b


class Sess:
    def __init__(self):
        self.calls = []

    def get(self, url, headers=None, timeout=0):
        self.calls.append(url)
        if "submissions" in url:
            return Resp({"name": "TEST FUND LP", "filings": {"recent": {
                "form": ["13F-HR/A", "13F-HR", "13F-HR"], "accessionNumber": ["0-0-1", "0000000000-26-000002", "0000000000-26-000001"],
                "reportDate": ["2026-09-30", "2026-09-30", "2026-06-30"], "filingDate": ["2026-11-20", "2026-11-14", "2026-08-14"]}}})
        if url.endswith("index.json"):
            return Resp({"directory": {"item": [{"name": "primary_doc.xml", "size": "900"}, {"name": "form13fInfoTable.xml", "size": "5000"}]}})
        return Resp(XML.encode())


class T(unittest.TestCase):
    def test_parse(self):
        rows = {(r[0], r[2]): r for r in sf.parse_info_table(XML)}
        self.assertEqual(rows[("037833100", "")][3], 1500000.0)       # 같은 종목은 합침
        self.assertEqual(rows[("037833100", "")][4], 7500.0)
        self.assertIn(("88160R101", "PUT"), rows)                      # 옵션은 따로
        self.assertNotIn(("111111111", ""), rows)                      # 채권 원금 제외

    def test_pick_and_latest(self):
        self.assertEqual(sf.pick_info_file({"directory": {"item": [{"name": "primary_doc.xml"}, {"name": "a.xml", "size": "9"}, {"name": "infotable.xml", "size": "3"}]}}), "infotable.xml")
        self.assertIsNone(sf.pick_info_file({}))

    def test_parse_funds(self):
        self.assertEqual(sf.parse_funds("1067983|버크셔, 1350694"), [(1067983, "버크셔"), (1350694, "CIK 1350694")])
        self.assertEqual(sf.parse_funds(""), sf.DEFAULT_FUNDS)

    def test_run_and_compare(self):
        conn = sqlite3.connect(":memory:")
        s = Sess()
        self.assertEqual(sf.run(conn, [(1, "테스트")], "ua", log=lambda m: None, session=s, sleep=0), 2)
        # 정정본(13F-HR/A)은 건너뛰고 최신 2개 분기만
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM f13_filing").fetchone()[0], 2)
        self.assertEqual(sf.run(conn, [(1, "테스트")], "ua", log=lambda m: None, session=s, sleep=0), 0)   # 다시 돌려도 새로 받지 않음
        out = sf.load(conn)[0]
        self.assertEqual(out["sec_name"], "TEST FUND LP")
        self.assertEqual(out["report_date"], "2026-09-30")
        self.assertTrue(all(r["kind"] == "유지" for r in out["cmp"]["rows"]))

    def test_compare_kinds(self):
        prev = [("A", "A사", "", 100.0, 10.0), ("B", "B사", "", 50.0, 10.0), ("C", "C사", "", 10.0, 1.0)]
        cur = [("A", "A사", "", 200.0, 20.0), ("B", "B사", "", 20.0, 4.0), ("D", "D사", "", 5.0, 1.0)]
        c = sf.compare(cur, prev)
        kinds = {r["cusip"]: r["kind"] for r in c["rows"]}
        self.assertEqual(kinds, {"A": "증가", "B": "감소", "D": "신규"})
        self.assertEqual([g["cusip"] for g in c["gone"]], ["C"])


class Cons(unittest.TestCase):
    def test_consensus(self):
        def fund(label, rows, gone=()):
            return dict(label=label, cmp=dict(rows=rows, gone=list(gone)))
        r = lambda c, k, pc="", v=100.0: dict(cusip=c, issuer=c + "사", pc=pc, value=v, kind=k)
        g = lambda c, v=50.0: dict(cusip=c, issuer=c + "사", pc="", prev_value=v)
        data = [fund("A", [r("X", "신규"), r("Y", "증가"), r("Z", "유지"), r("P", "신규", "PUT")], [g("W")]),
                fund("B", [r("X", "증가"), r("Y", "감소")], [g("W")]),
                dict(label="C", cmp=dict(rows=[r("X", "신규")], gone=[], first=True))]       # 직전 분기 없는 펀드는 제외
        out = sf.consensus(data)
        self.assertEqual([(x["cusip"], x["n"]) for x in out["buy"]], [("X", 2)])
        self.assertEqual([(x["cusip"], x["n"]) for x in out["sell"]], [("W", 2)])
        self.assertEqual(sf.consensus(None), {"buy": [], "sell": []})


if __name__ == "__main__":
    unittest.main()
