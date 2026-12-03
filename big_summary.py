"""큰 자금 화면의 '오늘의 한 줄 요약': 받아 둔 자료(선물·현물 투자자별 순매수, CFTC COT, 추세추종 추정, 13F)에서 눈에 띄는 신호만 골라 문장으로.
신호가 없으면 비어 있다. 방향을 단정하지 않고 '무엇이 관측됐는지'만 적는다."""
import big_money
import cftc_cot
import cta_model
import sec_13f


def _eok(v):
    return f"{abs(v):,.0f}"


def fund_flow_signals(bm):
    """big_money.load() 결과 → [(톤, 문장)]. 톤: up(사는 쪽)·down(파는 쪽)·info"""
    out = []
    fut = (bm or {}).get("FUT")
    if fut:
        st = fut["streak"]
        if abs(st) >= 3:
            out.append(("up" if st > 0 else "down", f"선물 외국인이 {abs(st)}일 연속 순{'매수' if st > 0 else '매도'} 중이에요."))
        k = (bm or {}).get("KOSPI")
        if k and fut["s20"]["foreign"] and k["s20"]["foreign"] and (fut["s20"]["foreign"] > 0) != (k["s20"]["foreign"] > 0):
            out.append(("info", f"최근 20일 외국인이 선물은 순{'매수' if fut['s20']['foreign'] > 0 else '매도'}({_eok(fut['s20']['foreign'])}), 코스피 현물은 순{'매수' if k['s20']['foreign'] > 0 else '매도'}({_eok(k['s20']['foreign'])})로 엇갈려요 — 헤지나 차익거래일 수 있어요."))
        if fut["s5"]["inst"] and fut["s5"]["foreign"] and (fut["s5"]["inst"] > 0) != (fut["s5"]["foreign"] > 0) and abs(fut["s5"]["inst"]) > abs(fut["s5"]["foreign"]) * 0.5:
            out.append(("info", f"최근 5일 선물에서 외국인({'+' if fut['s5']['foreign'] > 0 else '-'}{_eok(fut['s5']['foreign'])})과 기관({'+' if fut['s5']['inst'] > 0 else '-'}{_eok(fut['s5']['inst'])})이 반대로 움직였어요."))
    return out


def cot_signals(cot):
    """cftc_cot.load() 결과 → [(톤, 문장)]: 레버리지드 펀드 순포지션이 3년 중 극단인 선물"""
    lows, highs = [], []
    for code, name, grp, sm in cot or []:
        if sm.get("pct") is not None and sm["n"] >= 52:
            if sm["pct"] <= 10:
                lows.append(name)
            elif sm["pct"] >= 90:
                highs.append(name)
    out = []
    if lows:
        out.append(("down", f"레버리지드 펀드가 최근 3년 중 가장 크게 팔아 둔 쪽(하위 10%)인 선물: {', '.join(lows)}."))
    if highs:
        out.append(("up", f"레버리지드 펀드가 최근 3년 중 가장 크게 사 둔 쪽(상위 10%)인 선물: {', '.join(highs)}."))
    return out


def _state(x):
    return 1 if x > 0.05 else -1 if x < -0.05 else 0


def cta_signals(rows):
    """rows: [(이름, cta_model.analyze 결과)] → [(톤, 문장)]: 추정 노출이 20일 새 크게 변했거나 방향이 바뀐 지수"""
    cut, flip = [], []
    for name, a in rows:
        if not a or a.get("d20") is None:
            continue
        ex, prev = a["exposure"], a["exposure"] - a["d20"]
        if _state(ex) != _state(prev):
            flip.append(f"{name}({'롱' if ex > 0.05 else '숏' if ex < -0.05 else '중립'}으로)")
        elif a["d20"] <= -0.4:
            cut.append(name)
    out = []
    if flip:
        out.append(("info", f"추세추종 규칙의 방향이 20일 새 바뀐 지수: {', '.join(flip)}."))
    if cut:
        out.append(("down", f"추세추종 규칙의 추정 노출이 20일 새 크게 줄어든 지수: {', '.join(cut)}."))
    return out


def f13_signals(f13):
    """sec_13f.load() 결과 → [(톤, 문장)]: 3곳 이상이 함께 늘리거나 줄인 종목"""
    c = sec_13f.consensus(f13, min_funds=3, top=3)
    out = []
    if c["buy"]:
        out.append(("up", "13F에서 3곳 이상이 함께 늘리거나 신규 편입한 종목: " + ", ".join(f"{r['issuer']}({r['n']}곳)" for r in c["buy"]) + "."))
    if c["sell"]:
        out.append(("down", "13F에서 3곳 이상이 함께 줄이거나 정리한 종목: " + ", ".join(f"{r['issuer']}({r['n']}곳)" for r in c["sell"]) + "."))
    return out


def cta_rows(conn):
    import world_markets as wm
    rows = []
    for name, sym in [("코스피", "KOSPI")] + [(n, c) for n, c, _ in wm.INDEXES]:
        try:
            ser = [(d, v) for d, v in wm.index_series(conn, sym) if v]
        except Exception:
            continue
        rows.append((name, cta_model.analyze([d for d, _ in ser], [float(v) for _, v in ser])))
    return rows


def build(conn):
    """→ [(톤, 문장)] (자료가 없는 부분은 건너뜀)"""
    out = []
    for fn, arg in ((fund_flow_signals, lambda: big_money.load(conn)), (cot_signals, lambda: cftc_cot.load(conn)),
                    (cta_signals, lambda: cta_rows(conn)), (f13_signals, lambda: sec_13f.load(conn))):
        try:
            out += fn(arg())
        except Exception:
            continue
    return out
