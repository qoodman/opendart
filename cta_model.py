"""추세추종(CTA) 추정 포지션 (큰 자금 3단계): 지수 일별 가격만으로 '전형적인 추세추종 규칙'이 지금 얼마나 롱·숏인지 어림한다.
실제 CTA의 포지션이 아니다 — 운용사마다 규칙이 다르고 공개되지 않는다. 같은 단순 규칙을 적용했을 때의 방향과 '신호가 뒤집히는 가격'을 보여 주는 용도.
규칙: 1·3·6·12개월 수익률 부호의 평균(−1~+1) × 변동성 타깃(목표 10% / 실현 변동성, 최대 2배)."""
import math

WINDOWS = (21, 63, 126, 252)
TARGET_VOL = 0.10
MAX_LEV = 2.0


def vol(prices, n=60):
    """최근 n일 일간 수익률 표준편차 × √252"""
    p = prices[-(n + 1):]
    if len(p) < 21:
        return None
    r = [math.log(b / a) for a, b in zip(p, p[1:]) if a > 0 and b > 0]
    if len(r) < 20:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(252)


def signal(prices, end=None):
    """end일 기준 신호 (−1~+1, 창별 부호 평균). 자료가 252일 미만이면 가능한 창만 쓰고 (신호, 쓴 창 수)"""
    p = prices[:end] if end else prices
    votes = []
    for w in WINDOWS:
        if len(p) > w and p[-1 - w] > 0:
            r = p[-1] / p[-1 - w] - 1
            votes.append(1 if r > 0 else -1 if r < 0 else 0)
    if not votes:
        return None, 0
    return sum(votes) / len(votes), len(votes)


def exposure(prices, end=None):
    """변동성 타깃을 건 추정 노출 (−2~+2배) 또는 None"""
    p = prices[:end] if end else prices
    sg, n = signal(p)
    v = vol(p)
    if sg is None or not v:
        return None
    return max(-MAX_LEV, min(MAX_LEV, sg * TARGET_VOL / v))


def triggers(prices):
    """창별로 그 신호가 뒤집히는 가격(= 그 창 시작 시점의 가격)과 현재가 대비 거리 → [(창(일), 가격, 거리, 지금 방향)]"""
    out = []
    last = prices[-1]
    for w in WINDOWS:
        if len(prices) > w:
            base = prices[-1 - w]
            out.append((w, base, base / last - 1, 1 if last > base else -1))
    return out


def analyze(dates, prices):
    """→ dict(last, signal, n, exposure, d5, d20 (노출 변화), vol, triggers) 또는 None"""
    if len(prices) < 70:
        return None
    ex = exposure(prices)
    if ex is None:
        return None
    sg, n = signal(prices)
    e5 = exposure(prices, len(prices) - 5)
    e20 = exposure(prices, len(prices) - 20)
    return dict(date=dates[-1], close=prices[-1], signal=sg, n=n, exposure=ex, d5=None if e5 is None else ex - e5, d20=None if e20 is None else ex - e20,
                vol=vol(prices), triggers=triggers(prices))
