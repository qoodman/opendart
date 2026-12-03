"""메가트렌드 후보 찾기 (키워드 급증): 증권사 리포트·정책(법안·보도자료)·속보 제목에서 최근 2주에 갑자기 많이 나오는 단어를 찾는다.
새 테마는 주가보다 말이 먼저 늘어나는 경우가 많아 가장 이른 신호지만, 잡음도 많다(한 번 쏟아진 뉴스, 용어 유행). 제목만 보고 문서 수로 센다."""
import datetime as dt
import re
import sqlite3

RECENT_DAYS = 14
BASE_DAYS = 90
MIN_RECENT = 5          # 최근 구간에서 최소 이만큼의 문서에 나와야 함
MAX_DOC_SHARE = 0.2     # 최근 문서의 20% 넘게 나오는 단어는 일반어라 뺌

STOP = set("""
보고서 전망 기업 시장 실적 투자 증가 개선 상향 하향 유지 목표 목표가 주가 분기 올해 내년 지난 이번 대비 확대 감소 하락 상승 회복 기대 우려 가능 중심 관련 이후 이전 통해 위한 대한 따른 있는 없는
매수 매도 중립 의견 리포트 컨센서스 실적발표 발표 전략 분석 전환 성장 수혜 모멘텀 점검 확인 부각 지속 본격 신규 사상 최대 최저 최고 연속 개월 영업이익 매출 순이익 영업 이익 증권 기자 속보 단독 종합 업데이트
법안 개정 개정안 일부 법률 대표 발의 국회 정부 위원회 의원 제정 전부 규정 시행 시행령 운영 관리 지원 사업 제도 기본 기준 특별 공공 국가 국민
""".split())
EN_STOP = set("THE AND FOR WITH FROM THAT THIS INTO OVER AFTER ABOUT NEWS SAYS SAY WILL CAN NOT ARE WAS HAS HAVE NEW MORE LESS ONE TWO US".split())
JOSA = ("에서는", "으로는", "에서", "으로", "에는", "에도", "까지", "부터", "이다", "한다", "하는", "되는", "된다", "의", "은", "는", "이", "가", "을", "를", "에", "도", "와", "과", "로")
TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z][A-Za-z0-9&+\-]{1,}")


def tokens(title, exclude=frozenset()):
    """제목 → 중복 없는 키워드 집합 (조사 떼기·불용어·종목 이름 제외)"""
    out = set()
    for w in TOKEN_RE.findall(title or ""):
        if w[0].isascii():
            u = w.upper().strip("-&+")
            if len(u) < 2 or u in EN_STOP or u.isdigit():
                continue
            w = u
        else:
            for j in JOSA:
                if len(w) > len(j) + 1 and w.endswith(j):
                    w = w[:-len(j)]
                    break
            if len(w) < 2:
                continue
        if w in STOP or w in exclude:
            continue
        out.add(w)
    return out


def load_docs(conn, today, days=BASE_DAYS + RECENT_DAYS):
    """저장된 제목들 → [(날짜 'YYYY-MM-DD', 출처, 제목)] (리포트·정책·속보). 종목 이름은 별도 집합으로"""
    since = (today - dt.timedelta(days=days)).isoformat()
    docs, names = [], set()
    for sql, src in (("SELECT date, title, name FROM reports WHERE date >= ? AND title IS NOT NULL", "리포트"),
                     ("SELECT date, title, '' FROM policy_items WHERE date >= ?", "정책"),
                     ("SELECT substr(pub, 1, 10), title, '' FROM news_items WHERE substr(pub, 1, 10) >= ?", "속보")):
        try:
            for d, t, nm in conn.execute(sql, (since,)):
                if d and t:
                    docs.append((str(d)[:10], src, t))
                    if nm:
                        names.add(nm)
        except sqlite3.Error:
            continue
    try:
        names |= {n for (n,) in conn.execute("SELECT name FROM float_stock WHERE name IS NOT NULL")}
    except sqlite3.Error:
        pass
    return docs, names


def analyze(docs, names=frozenset(), today=None, recent_days=RECENT_DAYS, base_days=BASE_DAYS, min_recent=MIN_RECENT):
    """→ dict(rising=[...], fading=[...], n_recent, n_base). 항목: word, recent, base, rate_x(최근 비율 ÷ 기준 비율, 기준에 없으면 None=신규), src(출처별 최근 문서 수), ex(예시 제목)"""
    today = today or dt.date.today()
    r0 = (today - dt.timedelta(days=recent_days)).isoformat()
    b0 = (today - dt.timedelta(days=recent_days + base_days)).isoformat()
    ex_names = {n for n in names if n and len(n) >= 2}
    exclude = frozenset(ex_names) | frozenset(re.sub(r"\s", "", n) for n in ex_names)
    rec, base = {}, {}
    n_rec = n_base = 0
    examples = {}
    for d, src, title in docs:
        if d >= r0:
            n_rec += 1
            tgt = rec
        elif d >= b0:
            n_base += 1
            tgt = base
        else:
            continue
        for w in tokens(title, exclude):
            e = tgt.setdefault(w, [0, {}])
            e[0] += 1
            e[1][src] = e[1].get(src, 0) + 1
            if tgt is rec:
                examples.setdefault(w, []).append((d, title))
    if n_rec < 20 or n_base < 20:
        return dict(rising=[], fading=[], n_recent=n_rec, n_base=n_base)
    rising, fading = [], []
    for w, (c, srcs) in rec.items():
        if c < min_recent or c / n_rec > MAX_DOC_SHARE:
            continue
        b = base.get(w, [0, {}])[0]
        rate_r, rate_b = c / n_rec, b / n_base
        x = None if b == 0 else rate_r / rate_b
        if b == 0 or rate_r / rate_b >= 2.0:
            ex = sorted(examples[w], reverse=True)[:2]
            rising.append(dict(word=w, recent=c, base=b, rate_x=x, src=srcs, ex=[t for _, t in ex]))
    for w, (b, srcs) in base.items():
        if b < max(8, min_recent * 2):
            continue
        c = rec.get(w, [0, {}])[0]
        rate_b = b / n_base
        if rate_b >= 0.01 and (c / n_rec) <= rate_b * 0.4:
            fading.append(dict(word=w, recent=c, base=b, rate_x=(c / n_rec) / rate_b, src=srcs, ex=[]))
    rising.sort(key=lambda r: (-(r["rate_x"] if r["rate_x"] is not None else 99), -r["recent"]))
    fading.sort(key=lambda r: r["rate_x"])
    return dict(rising=rising[:30], fading=fading[:12], n_recent=n_rec, n_base=n_base)


def build(conn, today=None):
    today = today or dt.date.today()
    docs, names = load_docs(conn, today)
    return analyze(docs, names, today)
