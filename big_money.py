"""큰 자금 흐름 (1단계): 코스피200 선물과 코스피·코스닥 현물의 투자자별(개인·외국인·기관) 순매수.
네이버 증권 모바일 API가 날짜(bizdate)마다 하루치를 주므로, 평일을 거슬러 올라가며 받아 쌓는다 (키 불필요, 하루 3번 × 날짜 수).
네이버 표기값 그대로 저장하고(+/- 부호·쉼표 제거), 휴장일은 '받아도 날짜가 다르게' 와서 건너뛴다."""
import datetime as dt
import json
import sqlite3
import time

import requests

URL = "https://m.stock.naver.com/api/index/{sym}/trend"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"}
MARKETS = [("FUT", "코스피200 선물"), ("KOSPI", "코스피 현물"), ("KOSDAQ", "코스닥 현물")]


def ensure(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS big_flow (date TEXT, market TEXT, personal REAL, foreign_ REAL, inst REAL, PRIMARY KEY (date, market));
    CREATE TABLE IF NOT EXISTS big_skip (date TEXT PRIMARY KEY);
    """)


def num(s):
    """'+10,461' → 10461.0 (없으면 None)"""
    try:
        return float(str(s).replace(",", "").replace("+", "").strip())
    except (TypeError, ValueError):
        return None


def parse(js, want):
    """응답 dict → (personal, foreign, inst) 또는 None (다른 날짜가 오면 휴장일)"""
    if not isinstance(js, dict) or str(js.get("bizdate")) != want:
        return None
    v = (num(js.get("personalValue")), num(js.get("foreignValue")), num(js.get("institutionalValue")))
    return v if any(x is not None for x in v) else None


def fetch_day(sym, day, session=None):
    s = session or requests
    r = s.get(URL.format(sym=sym), params=dict(bizdate=day.strftime("%Y%m%d")), headers=HEADERS, timeout=15)
    if r.status_code != 200:
        raise ValueError(f"HTTP {r.status_code}")
    return parse(r.json(), day.strftime("%Y%m%d"))


def run(conn, days=130, today=None, log=print, progress=None, session=None, sleep=0.15):
    """최근 days일(달력일) 안의 평일 중 아직 없는 날을 받아 저장 → 새로 저장한 (날짜, 시장) 수. 최근 3일은 늘 다시 받음(장중·정정)"""
    ensure(conn)
    today = today or dt.date.today()
    have = {(d, m) for d, m in conn.execute("SELECT date, market FROM big_flow")}
    skip = {d for (d,) in conn.execute("SELECT date FROM big_skip")}
    n = fail = 0
    for k in range(days + 1):
        day = today - dt.timedelta(days=k)
        if day.weekday() >= 5:
            continue
        iso = day.isoformat()
        recent = k <= 3
        if iso in skip and not recent:
            continue
        if progress:
            progress(f"{iso} ({k}/{days})")
        got_any = False
        for sym, _ in MARKETS:
            if (iso, sym) in have and not recent:
                got_any = True
                continue
            try:
                v = fetch_day(sym, day, session)
            except Exception:
                fail += 1
                if fail >= 30 and n == 0:
                    raise RuntimeError("투자자별 매매동향을 받지 못해요")
                continue
            time.sleep(sleep)
            if v:
                conn.execute("INSERT OR REPLACE INTO big_flow VALUES (?,?,?,?,?)", (iso, sym, *v))
                n += 1
                got_any = True
        if not got_any and not recent:
            conn.execute("INSERT OR IGNORE INTO big_skip VALUES (?)", (iso,))
        if k % 10 == 0:
            conn.commit()
    conn.commit()
    log(f"[큰 자금] 새로 저장 {n}건 · 실패 {fail}")
    return n


def summarize(rows):
    """[(date, personal, foreign, inst)] 오래된 순 → {last, d1, s5, s20, s60, streak, cum[(date, 누적외국인)], ...} 또는 None"""
    rows = [r for r in rows if r[2] is not None]
    if not rows:
        return None
    f = [r[2] for r in rows]
    streak = 0
    sign = 1 if f[-1] > 0 else -1 if f[-1] < 0 else 0
    for x in reversed(f):
        if sign and (x > 0) == (sign > 0) and x != 0:
            streak += 1
        else:
            break
    s = lambda col, n: sum((r[col] or 0) for r in rows[-n:])
    cum, acc = [], 0.0
    for r in rows:
        acc += r[2]
        cum.append((r[0], acc))
    return dict(last=rows[-1][0], d1=dict(personal=rows[-1][1], foreign=rows[-1][2], inst=rows[-1][3]),
                s5=dict(personal=s(1, 5), foreign=s(2, 5), inst=s(3, 5)), s20=dict(personal=s(1, 20), foreign=s(2, 20), inst=s(3, 20)),
                s60=dict(personal=s(1, 60), foreign=s(2, 60), inst=s(3, 60)), streak=sign * streak, n=len(rows), cum=cum)


def load(conn):
    """→ {market: summarize(...)} (자료가 하나도 없으면 None)"""
    try:
        out = {}
        for sym, _ in MARKETS:
            rows = conn.execute("SELECT date, personal, foreign_, inst FROM big_flow WHERE market=? ORDER BY date", (sym,)).fetchall()
            sm = summarize(rows)
            if sm:
                out[sym] = sm
    except sqlite3.Error:
        return None
    return out or None


def run_job(db_path, status_path, log=print, days=130):
    import os
    st = dict(running=True, pid=os.getpid(), started=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), finished="",
              steps=[dict(name="코스피200 선물·코스피·코스닥 투자자별 순매수 받기", state="run", msg="시작")])

    def save():
        try:
            tmp = status_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, status_path)
        except OSError:
            pass
    save()
    last = {"t": 0.0}

    def prog(msg):
        if time.time() - last["t"] > 3:
            last["t"] = time.time()
            st["steps"][0]["msg"] = msg
            save()
    conn = sqlite3.connect(db_path)
    try:
        try:
            n = run(conn, days=days, log=log, progress=prog)
            st["steps"][0].update(state="ok", msg=f"새로 저장 {n}건")
        except Exception as e:
            st["steps"][0].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:160]}")
            log(f"큰 자금 받기 실패: {e}")
    finally:
        conn.close()
    st["running"] = False
    st["finished"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save()
