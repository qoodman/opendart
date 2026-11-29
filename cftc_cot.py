"""큰 자금 2단계: 미국 선물감독청(CFTC) COT 'Traders in Financial Futures' — 투자자 유형별 선물 순포지션 (주 1회, 화요일 기준·금요일 발표).
공개 API(publicreporting.cftc.gov, 키 불필요)에서 금융선물 몇 개를 받아 쌓는다. '레버리지드 펀드'가 헤지펀드·CTA 성격에 가장 가깝다
(CTA만 따로 떼지는 않음). 자산운용사(asset manager)·딜러도 같이 저장. 선물 한 종목의 포지션이라 그 자산 전체 보유와는 다르다."""
import datetime as dt
import sqlite3

import requests

URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
# (CFTC 계약 코드, 이름, 묶음)
CONTRACTS = [
    ("13874A", "S&P500 E-mini", "주가지수"), ("209742", "나스닥100 E-mini", "주가지수"), ("239742", "러셀2000 E-mini", "주가지수"),
    ("1170E1", "VIX", "변동성"),
    ("042601", "미국채 2년", "금리"), ("044601", "미국채 5년", "금리"), ("043602", "미국채 10년", "금리"), ("020601", "미국채 30년(장기)", "금리"),
    ("098662", "달러지수", "통화"), ("099741", "유로", "통화"), ("097741", "엔", "통화"),
]
NAMES = {c: (n, g) for c, n, g in CONTRACTS}


def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS cot_flow (date TEXT, code TEXT, lev_long REAL, lev_short REAL, am_long REAL, am_short REAL,
                    dealer_long REAL, dealer_short REAL, oi REAL, PRIMARY KEY (date, code))""")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def pick(row, *keys):
    """응답 한 줄에서 첫 번째로 있는 키의 숫자"""
    for k in keys:
        if k in row and _f(row[k]) is not None:
            return _f(row[k])
    return None


def parse_row(row):
    """API 한 줄 → (date, code, lev_long, lev_short, am_long, am_short, dealer_long, dealer_short, oi) 또는 None"""
    d = str(row.get("report_date_as_yyyy_mm_dd") or "")[:10]
    code = str(row.get("cftc_contract_market_code") or "").strip()
    ll = pick(row, "lev_money_positions_long", "lev_money_positions_long_all")
    ls = pick(row, "lev_money_positions_short", "lev_money_positions_short_all")
    if not d or not code or ll is None or ls is None:
        return None
    return (d, code, ll, ls, pick(row, "asset_mgr_positions_long", "asset_mgr_positions_long_all"), pick(row, "asset_mgr_positions_short", "asset_mgr_positions_short_all"),
            pick(row, "dealer_positions_long_all", "dealer_positions_long"), pick(row, "dealer_positions_short_all", "dealer_positions_short"), pick(row, "open_interest_all"))


def run(conn, weeks=160, today=None, log=print, session=None):
    """최근 weeks주를 받아 저장 → 저장한 줄 수. 이미 있으면 덮어씀(정정 반영)"""
    ensure(conn)
    s = session or requests
    today = today or dt.date.today()
    since = (today - dt.timedelta(weeks=weeks)).isoformat()
    codes = ",".join(f"'{c}'" for c, _, _ in CONTRACTS)
    r = s.get(URL, params={"$where": f"cftc_contract_market_code in ({codes}) AND report_date_as_yyyy_mm_dd >= '{since}T00:00:00.000'",
                           "$order": "report_date_as_yyyy_mm_dd", "$limit": "20000"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"CFTC 응답 {r.status_code}")
    n = 0
    data = r.json()
    for row in data:
        v = parse_row(row)
        if v:
            conn.execute("INSERT OR REPLACE INTO cot_flow VALUES (?,?,?,?,?,?,?,?,?)", v)
            n += 1
    conn.commit()
    log(f"[COT] 저장 {n}줄")
    if n == 0:
        keys = sorted(k for k in (data[0] if data else {}) if "lev" in k or "money" in k)[:6]
        raise RuntimeError("COT 자료를 읽지 못했어요 (응답 모양이 달라졌을 수 있어요" + (f": {', '.join(keys)}" if keys else "") + ")")
    return n


def percentile(vals, x):
    """x가 vals(과거 값들) 중 몇 % 위치인지 0~100"""
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return 100.0 * sum(1 for v in vals if v <= x) / len(vals)


def summarize(rows):
    """[(date, lev_long, lev_short, am_long, am_short, dealer_long, dealer_short, oi)] 오래된 순 → dict 또는 None"""
    rows = [r for r in rows if r[1] is not None and r[2] is not None]
    if not rows:
        return None
    net = [r[1] - r[2] for r in rows]
    last = rows[-1]
    am = None if last[3] is None or last[4] is None else last[3] - last[4]
    oi = last[7]
    return dict(date=last[0], lev_net=net[-1], lev_long=last[1], lev_short=last[2], d1=None if len(net) < 2 else net[-1] - net[-2],
                d4=None if len(net) < 5 else net[-1] - net[-5], pct=percentile(net[-156:], net[-1]), n=len(net),
                pct_oi=None if not oi else net[-1] / oi * 100, am_net=am, oi=oi,
                hist=[(r[0], r[1] - r[2]) for r in rows])


def load(conn):
    """→ [(코드, 이름, 묶음, summarize dict)] (자료가 없으면 None)"""
    try:
        out = []
        for code, name, grp in CONTRACTS:
            rows = conn.execute("SELECT date, lev_long, lev_short, am_long, am_short, dealer_long, dealer_short, oi FROM cot_flow WHERE code=? ORDER BY date", (code,)).fetchall()
            sm = summarize(rows)
            if sm:
                out.append((code, name, grp, sm))
    except sqlite3.Error:
        return None
    return out or None
