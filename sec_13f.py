"""큰 자금 4단계: SEC 13F — 운용자산 1억 달러 이상 기관이 분기마다 내는 미국 상장 주식 보유 신고. 고른 펀드의 최근 두 분기를 받아 비교한다.
무료 공개 자료(data.sec.gov / sec.gov Archives, 키 불필요, SEC 규칙상 요청 10회/초 이하·연락처가 든 User-Agent 필요).
한계: 분기 말 기준이고 45일 뒤에 나오며, 롱 포지션(주식·ETF·옵션)만 있어요 — 공매도·선물·한국 주식은 없고, 신고 제외 종목도 있어요."""
import datetime as dt
import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ET

import requests

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
# 기본 펀드 (CIK, 표시 이름). CIK는 SEC 응답의 이름과 함께 화면에 보여 주니 틀린 번호는 바로 보여요.
DEFAULT_FUNDS = [
    (1067983, "버크셔 해서웨이"), (1350694, "브리지워터"), (1037389, "르네상스 테크놀로지스"), (1423053, "시타델"),
    (1179392, "투시그마"), (1273087, "밀레니엄"), (1009207, "D.E. 쇼"), (1029160, "소로스 펀드"),
    (1336528, "퍼싱 스퀘어"), (1167483, "타이거 글로벌"), (1040273, "서드 포인트"), (1603466, "포인트72"), (1167557, "AQR"),
]


def parse_funds(text):
    """설정 문자열 '1067983|버크셔, 1350694|브리지워터' → [(cik, label)] (비면 기본값)"""
    out = []
    for part in re.split(r"[,\n]+", text or ""):
        m = re.match(r"\s*(\d{4,10})\s*(?:\|\s*(.+?))?\s*$", part)
        if m:
            out.append((int(m.group(1)), (m.group(2) or f"CIK {int(m.group(1))}").strip()))
    return out or list(DEFAULT_FUNDS)


def ensure(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS f13_filing (cik INTEGER, report_date TEXT, acc TEXT, filed TEXT, sec_name TEXT, label TEXT, total REAL, n INTEGER, PRIMARY KEY (cik, report_date));
    CREATE TABLE IF NOT EXISTS f13_hold (cik INTEGER, report_date TEXT, cusip TEXT, issuer TEXT, put_call TEXT, value REAL, shares REAL);
    CREATE INDEX IF NOT EXISTS f13_hold_i ON f13_hold (cik, report_date);
    """)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_info_table(xml_text):
    """13F 정보표 XML → [(cusip, issuer, put_call, value, shares)]. 같은 종목·옵션 구분은 합침. 값은 달러(2023년 이후 서식)"""
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    agg = {}
    for el in root.iter():
        if _local(el.tag).lower() != "infotable":
            continue
        f = {}
        for ch in el.iter():
            f.setdefault(_local(ch.tag).lower(), (ch.text or "").strip())
        try:
            value = float(f.get("value", "").replace(",", ""))
            shares = float(f.get("sshprnamt", "").replace(",", ""))
        except ValueError:
            continue
        if f.get("sshprnamttype", "SH").upper() == "PRN":      # 채권 원금은 주식 수가 아님
            continue
        key = (f.get("cusip", "").upper(), f.get("putcall", "").upper())
        cur = agg.get(key)
        if cur:
            cur[3] += value
            cur[4] += shares
        else:
            agg[key] = [key[0], f.get("nameofissuer", ""), key[1], value, shares]
    return [tuple(v) for v in agg.values()]


def pick_info_file(index_json):
    """파일 목록(index.json)에서 정보표 XML 이름 고르기 (primary_doc.xml 제외, 이름에 info·table이 있으면 우선, 아니면 가장 큰 xml)"""
    items = (index_json.get("directory") or {}).get("item") or []
    xmls = [i for i in items if str(i.get("name", "")).lower().endswith(".xml") and "primary_doc" not in str(i.get("name", "")).lower()]
    if not xmls:
        return None

    def size(i):
        try:
            return int(i.get("size") or 0)
        except ValueError:
            return 0
    pref = [i for i in xmls if re.search(r"info|table", i["name"], re.I)]
    return max(pref or xmls, key=size)["name"]


def latest_filings(sub_json, n=2):
    """submissions JSON → 최근 13F-HR n개 [(acc, report_date, filed)] (정정 13F-HR/A는 제외, 같은 기간은 한 번)"""
    r = (sub_json.get("filings") or {}).get("recent") or {}
    out, seen = [], set()
    for form, acc, rep, filed in zip(r.get("form", []), r.get("accessionNumber", []), r.get("reportDate", []), r.get("filingDate", [])):
        if form == "13F-HR" and rep not in seen:
            seen.add(rep)
            out.append((acc, rep, filed))
        if len(out) >= n:
            break
    return out


def _get(s, url, ua, tries=3):
    for k in range(tries):
        r = s.get(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}, timeout=40)
        if r.status_code == 200:
            return r
        if r.status_code in (429, 503):
            time.sleep(2 * (k + 1))
            continue
        raise RuntimeError(f"SEC 응답 {r.status_code} ({url.rsplit('/', 2)[-2][:24]})")
    raise RuntimeError("SEC가 요청을 제한했어요 (잠시 뒤 다시)")


def fetch_fund(conn, cik, label, ua, session=None, sleep=0.2, quarters=2, log=print):
    """한 펀드의 최근 분기들을 받아 저장 → 새로 받은 분기 수. 이미 받은 분기는 건너뜀"""
    s = session or requests
    sub = _get(s, SUBMISSIONS.format(cik=cik), ua).json()
    time.sleep(sleep)
    name = sub.get("name", "")
    n_new = 0
    for acc, rep, filed in latest_filings(sub, quarters):
        have = conn.execute("SELECT 1 FROM f13_filing WHERE cik=? AND report_date=? AND acc=?", (cik, rep, acc)).fetchone()
        if have:
            continue
        base = ARCHIVE.format(cik=cik, acc=acc.replace("-", ""))
        idx = _get(s, base + "index.json", ua).json()
        time.sleep(sleep)
        fn = pick_info_file(idx)
        if not fn:
            log(f"[13F] {label} {rep}: 정보표 파일을 못 찾았어요")
            continue
        holds = parse_info_table(_get(s, base + fn, ua).content)
        time.sleep(sleep)
        conn.execute("DELETE FROM f13_hold WHERE cik=? AND report_date=?", (cik, rep))
        conn.executemany("INSERT INTO f13_hold VALUES (?,?,?,?,?,?,?)", [(cik, rep, *h) for h in holds])
        conn.execute("INSERT OR REPLACE INTO f13_filing VALUES (?,?,?,?,?,?,?,?)", (cik, rep, acc, filed, name, label, sum(h[3] for h in holds), len(holds)))
        conn.commit()
        n_new += 1
    return n_new


def run(conn, funds, ua, log=print, progress=None, session=None, sleep=0.2):
    ensure(conn)
    n = fail = 0
    for i, (cik, label) in enumerate(funds):
        if progress:
            progress(f"{label} ({i + 1}/{len(funds)})")
        try:
            n += fetch_fund(conn, cik, label, ua, session=session, sleep=sleep, log=log)
        except Exception as e:
            fail += 1
            log(f"[13F] {label} 실패: {e}")
    if fail and fail == len(funds):
        raise RuntimeError("13F를 받지 못했어요 (SEC 접속·User-Agent 확인)")
    log(f"[13F] 새 분기 {n}개 · 실패 {fail}")
    return n


def compare(cur, prev):
    """두 분기의 보유 [(cusip, issuer, put_call, value, shares)] → dict(rows[...], total) — 변화: 신규·청산·증가·감소·유지"""
    pm = {(h[0], h[2]): h for h in prev}
    cm = {(h[0], h[2]): h for h in cur}
    total = sum(h[3] for h in cur) or 1.0
    rows = []
    for k, h in cm.items():
        p = pm.get(k)
        if not p:
            kind, chg = "신규", None
        else:
            chg = (h[4] / p[4] - 1) if p[4] else None
            kind = "증가" if chg is not None and chg > 0.05 else "감소" if chg is not None and chg < -0.05 else "유지"
        rows.append(dict(cusip=h[0], issuer=h[1], pc=h[2], value=h[3], shares=h[4], weight=h[3] / total, kind=kind, chg=chg))
    gone = [dict(cusip=p[0], issuer=p[1], pc=p[2], value=0.0, shares=0.0, weight=0.0, kind="청산", chg=-1.0, prev_value=p[3]) for k, p in pm.items() if k not in cm]
    return dict(rows=sorted(rows, key=lambda r: -r["value"]), gone=sorted(gone, key=lambda r: -r["prev_value"]), total=total)


def load(conn):
    """→ [dict(cik, label, sec_name, report_date, filed, total, n, prev_date, cmp)] (자료 없으면 None)"""
    try:
        funds = conn.execute("SELECT DISTINCT cik FROM f13_filing").fetchall()
        out = []
        for (cik,) in funds:
            fl = conn.execute("SELECT report_date, acc, filed, sec_name, label, total, n FROM f13_filing WHERE cik=? ORDER BY report_date DESC LIMIT 2", (cik,)).fetchall()
            if not fl:
                continue

            def holds(d):
                return conn.execute("SELECT cusip, issuer, put_call, value, shares FROM f13_hold WHERE cik=? AND report_date=?", (cik, d)).fetchall()
            cur = holds(fl[0][0])
            prev = holds(fl[1][0]) if len(fl) > 1 else None
            out.append(dict(cik=cik, label=fl[0][4], sec_name=fl[0][3], report_date=fl[0][0], filed=fl[0][2], total=fl[0][5], n=fl[0][6],
                            prev_date=fl[1][0] if len(fl) > 1 else None, prev_total=fl[1][5] if len(fl) > 1 else None,
                            cmp=compare(cur, prev) if prev is not None else compare(cur, cur) | dict(first=True)))
    except sqlite3.Error:
        return None
    return sorted(out, key=lambda x: -(x["total"] or 0)) or None


def consensus(data, min_funds=2, top=8):
    """load() 결과 → 여러 펀드가 같은 분기에 함께 움직인 종목: dict(buy=[...], sell=[...]).
    buy = 신규 편입 또는 주식 수 증가한 펀드가 min_funds곳 이상, sell = 전량 정리 또는 감소. 옵션(콜·풋)은 뺀다.
    각 항목: dict(issuer, cusip, funds[이름...], value(지금 평가액 합), n)"""
    agg = {"buy": {}, "sell": {}}
    for f in data or []:
        c = f.get("cmp") or {}
        if c.get("first"):
            continue                                   # 직전 분기가 없으면 비교 불가
        for r in c.get("rows", []):
            if r["pc"]:
                continue
            side = "buy" if r["kind"] in ("신규", "증가") else "sell" if r["kind"] == "감소" else None
            if side:
                d = agg[side].setdefault(r["cusip"], dict(issuer=r["issuer"], cusip=r["cusip"], funds=[], value=0.0))
                d["funds"].append(f["label"])
                d["value"] += r["value"]
        for r in c.get("gone", []):
            if r["pc"]:
                continue
            d = agg["sell"].setdefault(r["cusip"], dict(issuer=r["issuer"], cusip=r["cusip"], funds=[], value=0.0))
            d["funds"].append(f["label"])
            d["value"] += r.get("prev_value", 0.0)
    out = {}
    for side, m in agg.items():
        rows = [dict(v, n=len(v["funds"])) for v in m.values() if len(v["funds"]) >= min_funds]
        out[side] = sorted(rows, key=lambda r: (-r["n"], -r["value"]))[:top]
    return out


# 한국과 관련된 미국 상장 종목 (SEC 13F의 종목 이름은 대문자 약식이라 이름 패턴으로 찾음). (패턴, 표시 이름, 구분)
KOREA_PATTERNS = [
    (r"\bKOREA\b|\bKOR\b", "한국 ETF·펀드 (이름에 KOREA)", "ETF"),
    (r"^COUPANG\b", "쿠팡", "기업"), (r"^POSCO\b", "포스코홀딩스 (ADR)", "기업"), (r"^KB FINANCIAL\b", "KB금융 (ADR)", "기업"),
    (r"^SHINHAN\b", "신한지주 (ADR)", "기업"), (r"^WOORI FINANCIAL\b", "우리금융 (ADR)", "기업"), (r"^SK TELECOM\b", "SK텔레콤 (ADR)", "기업"),
    (r"^KT CORP\b", "KT (ADR)", "기업"), (r"^LG DISPLAY\b", "LG디스플레이 (ADR)", "기업"), (r"^GRAVITY CO\b", "그라비티", "기업"),
]


def korea_related(data):
    """load() 결과 → 한국 관련 종목별로 어느 펀드가 얼마나 들고 있고 직전 분기 대비 어땠는지.
    [dict(name, kind, total(평가액 합), funds=[(펀드, 평가액, 변화)])] 평가액 큰 순. 옵션(콜·풋)은 뺌"""
    pats = [(re.compile(p), name, kind) for p, name, kind in KOREA_PATTERNS]
    out = {}
    for f in data or []:
        c = f.get("cmp") or {}
        for r in c.get("rows", []):
            if r["pc"]:
                continue
            issuer = (r["issuer"] or "").upper()
            for rx, name, kind in pats:
                if rx.search(issuer):
                    key = (name, issuer) if kind == "ETF" else (name, name)
                    d = out.setdefault(key, dict(name=r["issuer"] if kind == "ETF" else name, kind=kind, total=0.0, funds=[]))
                    d["total"] += r["value"]
                    d["funds"].append((f["label"], r["value"], "" if c.get("first") else r["kind"]))
                    break
    return sorted(out.values(), key=lambda d: -d["total"])


def run_job(db_path, status_path, funds, ua, log=print):
    import os
    st = dict(running=True, pid=os.getpid(), started=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), finished="",
              steps=[dict(name="SEC 13F: 펀드별 최근 두 분기 받기", state="run", msg="시작")])

    def save():
        try:
            tmp = status_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, status_path)
        except OSError:
            pass
    save()
    conn = sqlite3.connect(db_path)
    try:
        try:
            def prog(m):
                st["steps"][0]["msg"] = m
                save()
            n = run(conn, funds, ua, log=log, progress=prog)
            st["steps"][0].update(state="ok", msg=f"새 분기 {n}개")
        except Exception as e:
            st["steps"][0].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:160]}")
            log(f"13F 실패: {e}")
    finally:
        conn.close()
    st["running"] = False
    st["finished"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save()
