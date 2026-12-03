"""메가트렌드 후보 찾기 (테마 흐름): 네이버 테마 265개의 일별 등락률·구성 종목 거래대금을 하루 한 번 쌓아서
어느 테마로 돈과 관심이 옮겨 가는지(올라오는 테마)와 식어 가는 테마를 보여 준다. 자료는 쌓인 날부터 늘어난다(처음엔 하루치).
테마 등락률은 네이버가 주는 '그날 구성 종목 평균 등락률'을 거래일별로 이어 곱한 값이라 지수가 아니다. 선행 신호가 아니라 이미 움직인 것의 확인이다."""
import datetime as dt
import sqlite3

import requests

BASE = "https://m.stock.naver.com/api/stocks/theme"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"}


def ensure(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS theme_daily (date TEXT, no INTEGER, name TEXT, chg REAL, rise INTEGER, fall INTEGER, n INTEGER, PRIMARY KEY (date, no));
    """)


def _f(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


def fetch_groups(session=None, sleep=0.2):
    """테마 목록 → [(no, name, chg%, rise, fall, n)]"""
    import time
    s = session or requests
    out, page = [], 1
    while True:
        r = s.get(BASE, params=dict(page=page, pageSize=100), headers=HEADERS, timeout=30)
        r.raise_for_status()
        d = r.json()
        gs = d.get("groups") or []
        for g in gs:
            c = _f(g.get("changeRate"))
            if c is not None:
                out.append((g["no"], g.get("name") or "", c, int(g.get("riseCount") or 0), int(g.get("fallCount") or 0), int(g.get("totalCount") or 0)))
        if len(gs) < 100 or page >= 10:
            break
        page += 1
        time.sleep(sleep)
    return out


def snapshot(conn, trade_date, session=None):
    """거래일 하루치 테마 등락률을 저장 (같은 날은 덮어씀) → 저장 개수. 거래일은 종목 목록의 마지막 거래일(주말·휴장에 다시 돌려도 같은 날 값)"""
    ensure(conn)
    rows = fetch_groups(session)
    if len(rows) < 100:
        raise RuntimeError("테마 목록을 받지 못했어요")
    conn.executemany("INSERT OR REPLACE INTO theme_daily VALUES (?,?,?,?,?,?,?)", [(trade_date, no, nm, c, ri, fa, n) for no, nm, c, ri, fa, n in rows])
    conn.execute("DELETE FROM theme_daily WHERE date < ?", ((dt.date.fromisoformat(trade_date) - dt.timedelta(days=400)).isoformat(),))
    conn.commit()
    return len(rows)


def collect_if_due(conn, session=None, log=print, hours=6, now=None):
    """수집 때마다 불리는 진입점: 6시간 안에 받았으면 건너뜀 → 결과 문구"""
    now = now or dt.datetime.now()
    conn.execute("CREATE TABLE IF NOT EXISTS flow_meta (key TEXT PRIMARY KEY, value TEXT)")
    r = conn.execute("SELECT value FROM flow_meta WHERE key='collected'").fetchone()
    if r and (now - dt.datetime.fromisoformat(r[0])).total_seconds() < hours * 3600:
        return "최근에 받음"
    n, t, day = collect(conn, session=session, log=log)
    conn.execute("INSERT OR REPLACE INTO flow_meta VALUES ('collected', ?)", (now.isoformat(timespec="seconds"),))
    conn.commit()
    return f"{day} 종목 {n} · 테마 {t}"


def collect(conn, session=None, log=print):
    """하루 한 번: 전 종목 종가·거래대금(종목 목록) → 테마 등락률 스냅샷. → (종목 수, 테마 수, 거래일)"""
    import float_stock
    n = float_stock.sync_last_close(conn, session=session, log=log)
    row = conn.execute("SELECT date, COUNT(*) c FROM px_last GROUP BY date ORDER BY c DESC LIMIT 1").fetchone()
    day = row[0] if row and row[0] else dt.date.today().isoformat()
    t = snapshot(conn, day, session)
    log(f"[테마 흐름] {day} 테마 {t}개")
    return n, t, day


def compound(chgs):
    v = 1.0
    for c in chgs:
        v *= 1 + c / 100.0
    return v - 1


def analyze(conn, today=None):
    """→ dict(days=쌓인 거래일 수, last=마지막 날짜, themes=[...]) 또는 None. 테마마다:
    name, no, chg1(마지막 날 등락률), mom5/mom20/mom60(쌓인 날이 충분할 때만), breadth(오른 종목 비율), share(그날 거래대금 비중 %), share_x(최근 거래대금 비중 ÷ 직전 20거래일 평균), top(거래대금 큰 구성 종목)"""
    try:
        dates = [d for (d,) in conn.execute("SELECT DISTINCT date FROM theme_daily ORDER BY date")]
    except sqlite3.Error:
        return None
    if not dates:
        return None
    last = dates[-1]
    hist = {}
    for d, no, nm, c in conn.execute("SELECT date, no, name, chg FROM theme_daily ORDER BY date"):
        hist.setdefault(no, []).append((d, nm, c))
    cur = {no: (ri, fa, n) for no, ri, fa, n in conn.execute("SELECT no, rise, fall, n FROM theme_daily WHERE date=?", (last,))}
    # 거래대금 비중
    tv_dates = []
    try:
        tv_dates = [d for (d,) in conn.execute("SELECT DISTINCT date FROM tv_hist ORDER BY date DESC LIMIT 21")]
    except sqlite3.Error:
        pass
    members, names = {}, {}
    try:
        for no, code, nm in conn.execute("SELECT no, code, name FROM theme_stocks"):
            members.setdefault(no, []).append(code)
            names[code] = nm
    except sqlite3.Error:
        pass
    tv = {}
    if tv_dates:
        for d, code, v in conn.execute(f"SELECT date, code, tv FROM tv_hist WHERE date IN ({','.join('?' * len(tv_dates))})", tv_dates):
            tv.setdefault(d, {})[code] = v
    tot = {d: sum(m.values()) or 1.0 for d, m in tv.items()}
    themes = []
    for no, h in hist.items():
        if h[-1][0] != last:
            continue                                   # 사라진 테마
        chgs = [c for _, _, c in h]
        t = dict(no=no, name=h[-1][1], chg1=chgs[-1], days=len(chgs))
        for k in (5, 20, 60):
            t[f"mom{k}"] = compound(chgs[-k:]) * 100 if len(chgs) >= k else None
        ri, fa, n = cur.get(no, (0, 0, 0))
        t["breadth"] = ri / n if n else None
        t["n"] = n
        mem = members.get(no, [])
        if mem and tv_dates:
            share = {d: sum(tv[d].get(c, 0.0) for c in mem) / tot[d] * 100 for d in tv}
            t["share"] = share.get(tv_dates[0])
            prev = [share[d] for d in tv_dates[1:] if d in share]
            t["share_x"] = (share[tv_dates[0]] / (sum(prev) / len(prev))) if prev and sum(prev) > 0 and len(prev) >= 5 else None
            top = sorted(mem, key=lambda c: -tv.get(tv_dates[0], {}).get(c, 0.0))[:3]
            t["top"] = [names.get(c, c) for c in top]
        else:
            t["share"] = t["share_x"] = None
            t["top"] = []
        themes.append(t)
    return dict(days=len(dates), last=last, themes=themes, tv_days=len(tv_dates))


def rank(a, min_members=5, top=15):
    """analyze() 결과 → dict(rising=[...], cooling=[...]).
    올라오는 테마: 거래대금 비중이 평소의 1.3배 이상이고(자료가 있으면) 최근 5일 등락이 플러스. 거래대금 자료가 없으면 마지막 날 등락률이 큰 순.
    식어 가는 테마: 20일 등락은 플러스인데 최근 5일이 마이너스이고 거래대금 비중이 평소의 0.8배 이하."""
    ts = [t for t in a["themes"] if t["n"] >= min_members]
    has_share = any(t["share_x"] is not None for t in ts)
    if has_share:
        rising = [t for t in ts if t["share_x"] is not None and t["share_x"] >= 1.3 and (t["mom5"] is None or t["mom5"] > 0)]
        rising.sort(key=lambda t: -(t["share_x"] * (1 + max(t["chg1"], 0) / 10)))
    else:
        rising = sorted(ts, key=lambda t: -t["chg1"])
    cooling = [t for t in ts if t["mom20"] is not None and t["mom5"] is not None and t["mom20"] > 0 > t["mom5"] and (t["share_x"] is None or t["share_x"] <= 0.8)]
    cooling.sort(key=lambda t: t["mom5"])
    return dict(rising=rising[:top], cooling=cooling[:top], has_share=has_share)


def run_job(db_path, status_path, log=print):
    import json
    import os
    import time
    st = dict(running=True, pid=os.getpid(), started=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), finished="",
              steps=[dict(name="종목 목록(종가·거래대금) → 테마 등락률 저장", state="run", msg="시작")])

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
            n, t, day = collect(conn, log=log)
            conn.execute("CREATE TABLE IF NOT EXISTS flow_meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT OR REPLACE INTO flow_meta VALUES ('collected', ?)", (dt.datetime.now().isoformat(timespec="seconds"),))
            conn.commit()
            st["steps"][0].update(state="ok", msg=f"{day} 종목 {n}개 · 테마 {t}개")
        except Exception as e:
            st["steps"][0].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:160]}")
            log(f"테마 흐름 받기 실패: {e}")
    finally:
        conn.close()
    st["running"] = False
    st["finished"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save()
