# -*- coding: utf-8 -*-
"""
DART 단순투자 — 서버용 (오라클 클라우드 등 리눅스 서버에서 매일 자동 실행 + 폰 대시보드)

    python dart_server.py run           매일 실행할 수집·분석 (systemd 타이머가 부름)
    python dart_server.py web           폰용 대시보드 (기본 127.0.0.1:8766, Tailscale로만 공개)
    python dart_server.py net-check     서버에서 DART·네이버·ntfy에 접속되는지 확인
    python dart_server.py notify-test   ntfy 알림 시험
    python dart_server.py status        마지막 실행 결과 보기

설정은 같은 폴더의 .env 파일 (.env.example 참고).
"""
import os, re, sys, json, time, sqlite3, argparse, threading, traceback, datetime as dt, multiprocessing
from pathlib import Path

ROOT = Path(__file__).resolve().parent


# 모든 시각(수집·업데이트 확인·알림·D-day 계산)을 한국 시간으로. 다른 지역 서버여도 같게 보이게 하고, 별도 프로세스(수집·분석)도 이 환경변수를 이어받아요.
# 다른 시간대를 쓰려면 .env/환경변수 DART_TZ (예: UTC). 서버가 이미 한국 시간이면 아무 일도 안 해요.
os.environ["TZ"] = os.environ.get("DART_TZ", "Asia/Seoul")
if hasattr(time, "tzset"):
    time.tzset()


# ---------------- 설정 ----------------
DOTENV_KEYS = set()   # .env에서 읽어 온 값들 (대시보드가 수집을 시작할 때 다시 읽게 빼 줌)


def read_env_file(path=ROOT / ".env"):
    out = {}
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def load_env(path=ROOT / ".env"):
    """간단한 .env 읽기 (KEY=VALUE, # 주석). 이미 있는 환경 변수가 우선."""
    for k, v in read_env_file(path).items():
        if k not in os.environ:
            os.environ[k] = v
            DOTENV_KEYS.add(k)


def set_env_value(key, value, if_empty=False, path=ROOT / ".env"):
    """.env 의 한 값을 바꿈 (없으면 추가). 바꿨으면 True."""
    path = Path(path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    found = False
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == key:
            found = True
            if if_empty and line.split("=", 1)[1].strip():
                return False
            lines[i] = f"{key}={value}"
    if not found:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return True


def check_dart_key(key):
    """DART API 키 확인. (정상 여부, 설명)"""
    import requests
    try:
        r = requests.get("https://opendart.fss.or.kr/api/list.json",
                         params=dict(crtfc_key=key, page_count=1), timeout=15)
        st = r.json().get("status")
    except Exception as e:
        return None, f"DART에 접속하지 못해 확인은 못 했습니다({type(e).__name__})."
    return {"000": (True, "정상"), "013": (True, "정상"), "010": (False, "등록되지 않은 키입니다."),
            "011": (False, "사용할 수 없는 키입니다."), "012": (False, "접근할 수 없는 IP입니다."),
            "020": (True, "정상 키지만 오늘 호출 한도를 넘었습니다."),
            }.get(st, (None, f"DART 응답 상태 {st}"))


def env_shared(key):
    """이 앱 .env에 없으면 같은 서버 부동산 앱(~/realestate/.env)의 값 (ECOS·공공데이터 등 공용 키)"""
    v = env(key)
    if v:
        return v
    return read_env_file(Path.home() / "realestate" / ".env").get(key, "")


def env(key, default=""):
    v = os.environ.get(key, "").strip()
    return v if v else default


def data_dir():
    d = Path(env("DART_DATA_DIR", str(ROOT / "data"))).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _enable_wal():
    """결과 DB를 WAL 방식으로: 수집이 쓰는 동안에도 화면(읽기)이 막히지 않게. 한 번 바꾸면 계속 유지되고, 못 바꾸면(수집이 쓰는 중) 다음 실행 때 다시 시도"""
    try:
        db = results_db()
        if not db.exists():
            return
        c = sqlite3.connect(str(db), timeout=3)
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        finally:
            c.close()
    except sqlite3.Error:
        pass


def results_db():
    return data_dir() / "results.sqlite"


def status_file():
    return data_dir() / "status.json"


def make_config():
    from dart_engine import Config
    today = dt.date.today()
    start = env("DART_START") or (today - dt.timedelta(days=int(env("DART_DAYS", "365")))).strftime("%Y%m%d")
    return Config(
        api_key=env("DART_API_KEY"), start=start, end=today.strftime("%Y%m%d"),
        keyword=env("DART_KEYWORD", "상황보고"), body_word=env("DART_BODY_WORD", "단순투자"),
        out_dir=str(data_dir()), add_prices=env("DART_PRICES", "1") != "0",
        workers=int(env("DART_WORKERS", "4")), parse_workers=int(env("DART_PARSE_WORKERS", "1")),
        daily_budget=int(env("DART_DAILY_BUDGET", "39000")), list_refresh=True)


# ---------------- 설정 화면에서 바꿀 수 있는 값 ----------------
AMOUNT_OPTS = {"0": "모든 공시", "100000000": "매수 1억 이상", "1000000000": "매수 10억 이상",
               "10000000000": "매수 100억 이상"}
SETTINGS_SPEC = [
    # (그룹, 키, 이름, 종류, 기본값, 설명)
    ("수집", "DART_DAYS", "조회 기간(일)", "int:30:1825", "365", "오늘부터 며칠 전까지 공시를 봅니다. 늘리면 다음 수집 때 그만큼 더 받습니다."),
    ("수집", "DART_START", "시작일 고정", "date", "", "예: 20260101. 비우면 위의 조회 기간을 씁니다."),
    ("수집", "DART_KEYWORD", "보고서명 검색어", "text", "상황보고", ""),
    ("수집", "DART_BODY_WORD", "본문 포함 단어", "text", "단순투자", "바꾸면 저장된 원문을 다시 분석합니다."),
    ("수집", "DART_RUN_TIMES", "자동 수집 시각", "times", "20:13", "24시간 형식. 여러 번이면 쉼표로: 08:30, 20:13"),
    ("수집", "DART_WEEKDAYS_ONLY", "평일에만 자동 수집", "bool", "0", ""),
    ("수집", "DART_PRICES", "주가 받기 (네이버 증권)", "bool", "1", "제출일 종가·최근 종가·그래프에 필요합니다."),
    ("수집", "HK_CONSENSUS", "증권사 리포트 받기: 한경컨센서스", "bool", "1", "목록에 목표가가 바로 나옵니다."),
    ("수집", "NAVER_RESEARCH", "증권사 리포트 받기: 네이버 증권", "bool", "1",
     "목표가·투자의견은 리포트마다 상세 화면에서 읽습니다(하루 최대 400건)."),
    ("알림", "DART_NOTIFY", "새 공시 알림 보내기", "bool", "1", ""),
    ("알림", "NTFY_TOPIC", "ntfy 주제", "text?", "", "폰 ntfy 앱에서 구독한 주제 이름. 부동산 앱과 같게 두면 한 곳에서 받습니다."),
    ("알림", "DART_NOTIFY_QUIET", "알림을 보내지 않는 시간대", "text?", "", "예: 23-7 (밤 11시~아침 7시, 한국 시간). 이 시간에 생긴 알림은 보내지 않고 버려요. 비우면 항상 보냅니다."),
    ("알림", "DART_NOTIFY_MIN_AMOUNT", "알림 기준", "choice", "0", "이보다 작은 매수만 있는 공시는 알리지 않습니다."),
    ("알림", "DART_NOTIFY_EX_NPS", "국민연금 공시는 알리지 않기", "bool", "0", ""),
    ("시장·정책", "DART_MARKET", "시장 지표 받기 (지수·금리·환율·통화량)", "bool", "1",
     "금리·환율·통화량은 한국은행 ECOS 키가 필요합니다. 이 앱 .env에 없으면 부동산 앱 키를 씁니다."),
    ("시장·정책", "DART_LASTPX", "종목 목록 종가·테마 흐름 받기", "bool", "1",
     "시장 수집 때 코스피·코스닥 전 종목의 마지막 종가·거래대금과 테마 265개의 등락률을 받아 쌓습니다 (6시간에 한 번, 네이버 시총 목록 80쪽 안팎, 키 불필요). 종목 목록의 '최근 종가'와 메가트렌드 흐름 화면에 씁니다."),
    ("시장·정책", "DART_BIGMONEY", "큰 자금 흐름 받기 (선물·현물 투자자별 순매수)", "bool", "1",
     "시장 수집 때 코스피200 선물·코스피·코스닥의 개인·외국인·기관 순매수를 최근 며칠치 받아 쌓습니다 (네이버, 키 불필요)."),
    ("시장·정책", "SEC_13F_FUNDS", "13F로 볼 펀드 목록", "text?", "",
     "한 줄에 하나 또는 쉼표로 'CIK|이름' (예: 1067983|버크셔). 비우면 버크셔·브리지워터·르네상스·시타델 등 13곳. CIK는 sec.gov에서 회사를 검색하면 보여요."),
    ("시장·정책", "SEC_USER_AGENT", "SEC 요청에 쓸 이름·연락처", "text?", "",
     "SEC는 요청에 이름과 연락처를 적길 권해요. 예: 'MyApp me@example.com'. 비우면 기본 이름만 보내요."),
    ("시장·정책", "DART_POLICY", "주식 정책 소식 받기 (보도자료·법령·국회 법안)", "bool", "1",
     "공공데이터포털·법제처·열린국회정보 키를 부동산 앱과 같이 씁니다."),
    ("시장·정책", "DART_POLICY_NOTIFY", "새 정책 소식 알림 보내기", "bool", "1", "첫 수집은 기준선이라 알림이 없습니다."),
    ("알림", "DART_DISPUTE_ALERT", "지분분쟁 단계 변화 알림", "bool", "0",
     "분쟁 단계가 새로 '시작'·'치열'이 된 종목을 알립니다. 기본은 꺼짐 — 아이디어 → 지분분쟁 화면에서 직접 보세요."),
    ("알림", "DART_SCORE_NOTIFY", "종합 점수가 크게 바뀐 종목 알림", "bool", "1",
     "아이디어 종합 점수가 7일 사이 10점 넘게 오르거나 내린 종목을 알립니다 (종목당 7일에 한 번, 최대 6개). 점수 기록이 쌓인 뒤(수집 5일 이상)부터 나옵니다."),
    ("알림", "DART_BONDS_NOTIFY", "새 채권·증자 공시 알림", "bool", "1",
     "전환사채·신주인수권부사채·교환사채·유상증자 결정 공시가 새로 올라오면 알립니다 (공시당 한 번, 최대 8건 표시). 첫 수집은 기준선이라 알림이 없습니다."),
    ("시장·정책", "DART_INDUSTRY", "업종 매핑 받기 (하락 점검의 업종별 기여도)", "bool", "1",
     "네이버 증권 업종 79개의 구성 종목을 주 1회 받습니다 (호출 100번 안팎, 키 불필요)."),
    ("알림", "DART_LIGHTS_NOTIFY", "하락 원인 신호 변화 알림", "bool", "1",
     "시장·정책 수집 때 하락 점검의 원인 신호(금리·반도체 쏠림·외국인·환율·신용·정책·법안)가 새로 켜지거나 꺼지면 알립니다. 첫 기록은 기준선이라 알림이 없습니다."),
    ("시장·정책", "DART_BILL_WATCH", "법안 ↔ 종목 감시 (시장 → 법안·종목)", "bool", "1",
     "감시 규칙(예: 글로벌텍스프리)에 맞는 국회 법안을 받아 종목에 연결하고, 연결 종목 주가를 받아 단계별 반응을 계산합니다."),
    ("알림", "DART_BILL_NOTIFY", "관심 법안 소식 알림", "bool", "1",
     "감시 규칙·직접 연결한 법안이 종목에 새로 연결되거나 새 단계(소관위·법사위·본회의 처리)에 들어가면 알립니다. 규칙을 처음 돌릴 때는 알림이 없습니다."),
    ("시장·정책", "DART_THEMES", "테마·업종 받기 (법안 → 기업 짐작)", "bool", "1",
     "네이버 증권 테마 265개의 구성 종목을 주 1회 받습니다 (호출 300번 안팎, 키 불필요). 법안 조회에서 영향 기업 후보를 찾는 데 씁니다."),
    ("시장·정책", "DART_BILL_FEED", "국회 발의법률안 전체 받기 (법안 조회)", "bool", "1",
     "열린국회정보 키가 있으면 22대 국회 발의법률안 중 최근 120일치를 저장합니다 (한 번에 최대 45쪽)."),
    ("시장·정책", "DART_LEGIS", "입법 영향 기업 계산 (아이디어 → 입법 영향)", "bool", "1",
     "입법 중인 법안마다 영향을 받을 수 있는 기업 후보·공포 시기를 미리 계산해 둡니다 (수집 때)."),
    ("시장·정책", "DART_BILL_TEXT_PER_RUN", "법안 제안이유 받기 (한 번에 최대 건수)", "int:0:1000", "100",
     "국회 의안정보 페이지에서 제안이유를 읽어 영향 기업 짐작을 정확하게 합니다. 0이면 받지 않아요. 연속 5번 실패하면 멈춰요."),
    ("알림", "DART_LEGIS_NOTIFY", "관심 종목 입법 소식 알림", "bool", "1",
     "입법 영향 탭에서 정한 관심 종목에 영향을 주는 법안이 새로 생기거나 단계(소관위·법사위·본회의)가 바뀌거나 공포(확정·예상)가 잡히면 알립니다. 관심 종목을 처음 넣을 때는 알리지 않아요."),
    ("시장·정책", "DART_ETF_SHARE", "ETF 거래대금 비중 받기 (시장 지표)", "bool", "1",
     "KRX 키가 있어야 합니다. KRX 'ETF 일별매매정보'를 이용신청하면 과거까지 채우고, 아니면 장 마감 뒤(16시 이후) 수집한 날부터 쌓입니다."),
    ("시장·정책", "DART_NEWS", "해외 통신 속보 제목 받기 (로이터·AP·블룸버그·연합)", "bool", "1",
     "구글 뉴스 검색으로 제목·링크만 모읍니다 (실시간이 아니라 몇 분~수십 분 늦을 수 있어요). 시장 → 속보 화면에서 봅니다."),
    ("시장·정책", "DART_NEWS_MINUTES", "속보 확인 간격(분)", "int:10:240", "20", "서버가 10분마다 확인하는 때 이 간격이 지났으면 받습니다."),
    ("알림", "DART_NEWS_NOTIFY", "증시 속보 알림", "bool", "1", "속보·긴급 기사나 아래 키워드가 든 새 기사를 알립니다 (한 번에 최대 5건, 최근 6시간 안 기사만). 처음 받은 기사는 알리지 않습니다."),
    ("알림", "DART_NEWS_KEYWORDS", "속보 알림 키워드", "text?", "", "쉼표로 구분, 영어·한글 모두 가능. 비우면: 속보,Fed,연준,FOMC,금리,관세,tariff,환율,반도체"),
    ("시장·정책", "DART_CAL_NOTIFY", "내일 주요 증시 일정 알림 (저녁 6시)", "bool", "1",
     "달력의 ★ 일정(동시만기·휴장·FOMC·MSCI 반영·직접 추가한 중요 일정 등)이 내일이면 전날 저녁에 알립니다."),
    ("업데이트", "DART_AUTO_UPDATE", "매일 새벽 5시에 자동 업데이트", "bool", "0",
     "GitHub에 새 버전이 있으면 받아서 설치합니다. 수집 중이면 다음 날로 미룹니다."),
    ("화면", "DASHBOARD_URL", "이 대시보드 주소", "url", "", "알림을 눌렀을 때 열 주소. 예: https://dart.xxxx.ts.net"),
    ("화면", "REALESTATE_URL", "부동산 대시보드 주소", "url", "", "위쪽 메뉴의 '부동산 ↗' 링크"),
    ("화면", "NAV_LINKS", "다른 대시보드 바로가기", "links", "", "한 줄에 하나씩 '이름 | 주소'. 위쪽 메뉴에 붙습니다."),
    ("성능", "DART_WORKERS", "동시 다운로드 수", "int:1:8", "4", "부동산 앱이 느려지면 2로 줄이세요."),
    ("성능", "DART_PARSE_WORKERS", "동시 분석 수", "int:1:4", "1", "메모리 1GB 서버는 1을 권장합니다."),
]
CHOICES = {"DART_NOTIFY_MIN_AMOUNT": AMOUNT_OPTS}


def parse_links(raw):
    """'이름|주소;;이름|주소' 또는 여러 줄 → [(이름, 주소)]"""
    out = []
    for part in raw.replace(";;", "\n").splitlines():
        if "|" in part:
            name, url = (x.strip() for x in part.split("|", 1))
            if name and url.startswith(("http://", "https://")):
                out.append((name, url))
    return out


def clean_setting(kind, raw):
    """화면에서 들어온 값 → (.env에 쓸 값, 오류 문구 또는 None)"""
    raw = (raw or "").strip()
    if kind.startswith("int"):
        _, lo, hi = kind.split(":")
        if not raw.isdigit() or not int(lo) <= int(raw) <= int(hi):
            return None, f"{lo}~{hi} 사이 숫자로 넣어주세요."
        return raw, None
    if kind == "bool":
        return ("1" if raw in ("1", "on", "true") else "0"), None
    if kind == "date":
        d = re.sub(r"\D", "", raw)
        if not d:
            return "", None
        try:
            dt.datetime.strptime(d, "%Y%m%d")
        except ValueError:
            return None, "20260101처럼 8자리 날짜로 넣어주세요."
        return d, None
    if kind == "times":
        times = [t.strip() for t in raw.replace("，", ",").split(",") if t.strip()]
        out = []
        for t in times:
            m = re.fullmatch(r"(\d{1,2}):?(\d{2})", t)
            if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
                return None, "20:13처럼 시:분으로 넣어주세요."
            out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        if not out:
            return None, "시각을 하나 이상 넣어주세요."
        return ", ".join(sorted(set(out))), None
    if kind == "url":
        if raw and not raw.startswith(("http://", "https://")):
            return None, "https:// 로 시작하는 주소를 넣어주세요."
        return raw.rstrip("/"), None
    if kind == "links":
        links = parse_links(raw)
        bad = [l for l in raw.splitlines() if l.strip() and "|" not in l]
        if bad:
            return None, f"'이름 | 주소' 형식이 아닌 줄이 있습니다: {bad[0][:30]}"
        return ";;".join(f"{n}|{u}" for n, u in links), None
    if kind == "choice":
        return raw, None
    if kind == "text" and not raw:
        return None, "비워 둘 수 없습니다."
    if any(c in raw for c in "\n\r"):
        return None, "한 줄로 넣어주세요."
    return raw, None


def current_settings():
    vals = read_env_file()
    return {key: vals.get(key, "") or default for _, key, _, _, default, _ in SETTINGS_SPEC}


def apply_settings(form, only=None):
    """설정 화면 저장. only를 주면 그 키들만. (바뀐 이름 목록, {키: 오류})"""
    cur, changed, errors = current_settings(), [], {}
    for _, key, label, kind, default, _ in SETTINGS_SPEC:
        if only is not None and key not in only:
            continue
        if kind == "bool":
            raw = form.get(key, "0")          # 체크 해제된 칸은 전송되지 않음
        elif key not in form:
            continue
        else:
            raw = form[key]
        if kind == "choice" and raw not in CHOICES.get(key, {}):
            continue
        val, err = clean_setting(kind, raw)
        if err:
            errors[key] = err
            continue
        if val != cur.get(key, ""):
            set_env_value(key, val)
            changed.append(label)
    return changed, errors


def run_times():
    out = []
    for t in env("DART_RUN_TIMES", "20:13").split(","):
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", t)
        if m:
            out.append(dt.time(int(m.group(1)), int(m.group(2))))
    return sorted(out) or [dt.time(20, 13)]


def next_auto_run(now=None):
    now = now or dt.datetime.now()
    weekdays = env("DART_WEEKDAYS_ONLY", "0") == "1"
    for add in range(0, 8):
        day = now.date() + dt.timedelta(days=add)
        if weekdays and day.weekday() >= 5:
            continue
        for t in run_times():
            when = dt.datetime.combine(day, t)
            if when > now:
                return when
    return None


# ---------------- 알림 (ntfy) ----------------
def parse_quiet(text):
    """'23-7' → (23, 7) (시작 시, 끝 시; 자정을 넘겨도 됨). 비었거나 모양이 틀리면 None"""
    import re as _re
    m = _re.fullmatch(r"\s*(\d{1,2})\s*[-~]\s*(\d{1,2})\s*", text or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if 0 <= a <= 24 and 0 <= b <= 24 and a != b else None


def in_quiet(hour, quiet):
    if not quiet:
        return False
    a, b = quiet
    return (a <= hour < b) if a < b else (hour >= a or hour < b)


def notify_gate(title, now=None, state_path=None):
    """알림을 보내도 되는지: (허용, 이유). 조용한 시간대면 막고, 하루 한도를 넘으면 막되 한도 도달 안내는 하루 한 번만 허용.
    시험 알림은 늘 허용. 시각은 한국 시간(서버 TZ)."""
    if title.startswith("DART 알림 시험"):
        return True, ""
    now = now or dt.datetime.now()
    if in_quiet(now.hour, parse_quiet(env("DART_NOTIFY_QUIET", ""))):
        return False, "조용한 시간"
    try:
        cap = int(env("DART_NOTIFY_DAILY_MAX", "0"))
    except ValueError:
        cap = 0
    if cap <= 0:
        return True, ""
    path = state_path or (data_dir() / "notify_count.json")
    st = {}
    try:
        st = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    today = now.date().isoformat()
    if st.get("date") != today:
        st = dict(date=today, n=0, warned=False)
    if st["n"] < cap:
        st["n"] += 1
        ok, why = True, ""
    elif not st.get("warned"):
        st["warned"] = True
        ok, why = True, "한도 안내"
    else:
        ok, why = False, "하루 한도"
    try:
        Path(path).write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        pass
    return ok, why


def notify(title, message, click="", tags=("chart_with_upwards_trend",)):
    """ntfy 앱으로 푸시. NTFY_TOPIC이 없으면 화면에만 출력. 조용한 시간·하루 한도(설정)에 걸리면 보내지 않음."""
    topic = env("NTFY_TOPIC")
    print(f"[알림] {title}\n{message}", flush=True)
    if not topic:
        return False
    ok, why = notify_gate(title)
    if not ok:
        print(f"[알림 보류] {why}: {title}", flush=True)
        return False
    if why == "한도 안내":
        title, message = "오늘 알림 한도에 도달했어요", f"하루 {env('DART_NOTIFY_DAILY_MAX', '0')}건을 넘겨 오늘 남은 알림은 보내지 않아요. 내용은 대시보드에서 확인하세요."
    import requests
    payload = {"topic": topic, "title": title, "message": message, "tags": list(tags)}
    if click:
        payload["click"] = click
    # 한글 제목은 HTTP 헤더에 못 넣어서 JSON 방식으로 보냄
    r = requests.post(env("NTFY_SERVER", "https://ntfy.sh").rstrip("/"), json=payload, timeout=15)
    if r.status_code >= 300:
        raise RuntimeError(f"ntfy 발송 실패: {r.status_code} {r.text[:200]}")
    return True


def won(v):
    try:
        return f"{float(v):,.0f}원"
    except (TypeError, ValueError):
        return "-"


def score_alerts(log=print):
    """종합 점수가 7일 사이 10점 넘게 바뀐 종목을 알림 (종목당 7일에 한 번)"""
    import scorehist
    conn = sqlite3.connect(results_db())
    try:
        moves = scorehist.big_moves(conn)
        names = {}
        try:
            names = {r[0]: r[1] for r in conn.execute("SELECT 종목코드, MAX(종목명) FROM summary GROUP BY 종목코드")}
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    state_path = data_dir() / "score_alert_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    today = dt.date.today()
    fresh = [m for m in moves if m[0] not in state or (today - dt.date.fromisoformat(state[m[0]])).days >= 7]
    if not fresh:
        return 0
    lines = [f"{'▲' if d > 0 else '▼'} {names.get(c, c)} {d:+.0f}점 (지금 {now:.0f}점)" for c, d, now in fresh]
    url = env("DASHBOARD_URL")
    try:
        notify(f"종합 점수 큰 변화 {len(fresh)}건", "\n".join(lines), click=(url.rstrip("/") + "/ideas") if url else "", tags=("bar_chart",))
    except Exception as e:
        log(f"점수 알림 실패: {e}")
        return 0
    for c, _, _ in fresh:
        state[c] = today.isoformat()
    try:
        state_path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    return len(fresh)


def bond_alerts(log=print):
    """새로 알게 된 전환사채·신주인수권부사채·교환사채·유상증자 결정 공시를 알림 (공시당 한 번, 첫 수집은 기준선)"""
    import dart_bonds
    conn = sqlite3.connect(results_db())
    try:
        rows = dart_bonds.recent_rows(conn)
        names = {}
        try:
            names = {r[0]: r[1] for r in conn.execute("SELECT 종목코드, MAX(종목명) FROM summary GROUP BY 종목코드")}
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    state_path = data_dir() / "bond_alert_state.json"
    try:
        seen = set(json.loads(state_path.read_text(encoding="utf-8")))
        first = False
    except (OSError, ValueError):
        seen, first = set(), True
    fresh = [r for r in rows if r[1] not in seen]
    if fresh and not first:
        lines = []
        for code, _, d, kind, _, amount, price in fresh[:8]:
            extra = " · ".join(x for x in (f"규모 {int(amount):,}" if str(amount).replace(",", "").isdigit() else "",
                                           f"가격 {price}" if price else "") if x)
            lines.append(f"[{kind}] {names.get(code, code)} {d}" + (f" ({extra})" if extra else ""))
        if len(fresh) > 8:
            lines.append(f"…외 {len(fresh) - 8}건")
        url = env("DASHBOARD_URL")
        try:
            notify(f"채권·증자 공시 {len(fresh)}건", "\n".join(lines), click=(url.rstrip("/") + "/ideas") if url else "", tags=("page_facing_up",))
        except Exception as e:
            log(f"채권·증자 알림 실패: {e}")
            return 0
    seen |= {r[1] for r in fresh}
    try:
        state_path.write_text(json.dumps(sorted(seen)[-1000:]), encoding="utf-8")
    except OSError:
        pass
    return 0 if first else len(fresh)


def notify_filter(by_rep):
    """설정의 알림 기준(최소 매수금액, 국민연금 제외)에 맞는 공시만"""
    min_amt = float(env("DART_NOTIFY_MIN_AMOUNT", "0") or 0)
    ex_nps = env("DART_NOTIFY_EX_NPS", "0") == "1"
    out = {}
    for rno, rows in by_rep.items():
        if ex_nps and "국민연금" in (rows[0].get("제출인") or ""):
            continue
        amt = sum((r.get("증감") or 0) * (r.get("단가") or 0) for r in rows if (r.get("증감") or 0) > 0)
        if amt < min_amt:
            continue
        out[rno] = rows
    return out


def describe_new(rows_by_report):
    """새 공시 묶음 → 알림 문장 줄들 (보고서마다 한 줄)"""
    lines = []
    for rno, rows in rows_by_report.items():
        r0 = rows[0]
        buys = [r for r in rows if (r.get("증감") or 0) > 0 and (r.get("단가") or 0) > 0]
        sells = [r for r in rows if (r.get("증감") or 0) < 0]
        who = r0.get("제출인") or ""
        if buys:
            qty = sum(r["증감"] for r in buys)
            avg = sum(r["증감"] * r["단가"] for r in buys) / qty
            txt = f"{r0['종목명']} — {who} 매수 {qty:,.0f}주 평균 {won(avg)}"
        elif sells:
            txt = f"{r0['종목명']} — {who} 매도 {-sum(r['증감'] for r in sells):,.0f}주"
        else:
            txt = f"{r0['종목명']} — {who} 변동 보고"
        if r0.get("제출일종가") is not None:
            txt += f" (제출일 종가 {won(r0['제출일종가'])})"
        lines.append(txt)
    return lines


# ---------------- 결과 저장 ----------------
SUMMARY_COLS = ["종목명", "종목코드", "시장", "제출인", "제출일", "제출일종가", "변동일", "매수수량", "매수금액", "평균매수단가"]
DETAIL_COLS = ["종목명", "종목코드", "회사", "보고서", "제출일", "제출일종가", "접수번호", "보유목적", "제출인",
               "보고자", "변동일", "방법", "종류", "증감", "단가", "시장",
               "직전보유수량", "직전보유비율", "이번보유수량", "이번보유비율"]


def save_results(detail, summary, run_info, prices=None, opens=None):
    """대시보드가 읽을 results.sqlite 갱신. 새로 본 공시(접수번호) 목록을 돌려줌."""
    import pandas as pd
    path = results_db()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS seen (rcept_no TEXT PRIMARY KEY, first_seen TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS runs (started TEXT, finished TEXT, ok INTEGER,"
                     " info TEXT)")
        seen = {r[0] for r in conn.execute("SELECT rcept_no FROM seen")}
        first_run = not seen
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        reports = sorted({d["접수번호"] for d in detail})
        new = [r for r in reports if r not in seen]
        conn.executemany("INSERT OR IGNORE INTO seen VALUES (?, ?)",
                         [(r, "기준선" if first_run else now) for r in new])
        conn.commit()
    finally:
        conn.close()
    # 표 두 개는 통째로 바꿈 (읽는 쪽이 중간 상태를 보지 않게 임시 표에 쓴 뒤 이름 바꾸기)
    conn = sqlite3.connect(path)
    try:
        df = pd.DataFrame(detail) if detail else pd.DataFrame(columns=DETAIL_COLS)
        if summary.empty and not len(summary.columns):
            summary = pd.DataFrame(columns=SUMMARY_COLS)
        df.to_sql("detail_new", conn, if_exists="replace", index=False)
        summary.to_sql("summary_new", conn, if_exists="replace", index=False)
        with conn:
            conn.execute("DROP TABLE IF EXISTS detail")
            conn.execute("DROP TABLE IF EXISTS summary")
            conn.execute("ALTER TABLE detail_new RENAME TO detail")
            conn.execute("ALTER TABLE summary_new RENAME TO summary")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_detail_code ON detail(종목코드)")
            if prices is not None:
                write_prices(conn, prices, opens)
            conn.execute("CREATE INDEX IF NOT EXISTS ix_detail_rno ON detail(접수번호)")
            conn.execute("INSERT INTO runs VALUES (?, ?, 1, ?)",
                         (run_info["started"], now, json.dumps(run_info, ensure_ascii=False)))
    finally:
        conn.close()
    return ([] if first_run else new), first_run


def add_report_prices(eng, prices):
    """리포트가 나온 종목도 주가를 받아 둠 (리포트 날 종가·상승여력·그래프용). 하루 한 번 받은 건 재사용."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        conn = sqlite3.connect(results_db())
        since = (dt.date.today() - dt.timedelta(days=200)).isoformat()
        rows = conn.execute("SELECT code, MIN(date) FROM reports WHERE date >= ? GROUP BY code", (since,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return prices
    need = {c: d.replace("-", "") for c, d in rows if c and c not in prices}
    if not need:
        return prices
    print(f"[리포트] 리포트 종목 주가 {len(need)}개 받는 중", flush=True)
    out = dict(prices)

    def one(item):
        code, since_d = item
        try:
            return code, eng.fetch_prices(code, since_d)
        except Exception:
            return code, {}
    with ThreadPoolExecutor(max(1, min(4, eng.cfg.workers))) as ex:
        for code, p in ex.map(one, need.items()):
            if p:
                out[code] = p
    print(f"[리포트] 리포트 종목 주가 {sum(1 for c in need if c in out)}/{len(need)}개", flush=True)
    return out


def write_prices(conn, prices, opens=None):
    """그래프·리포트용 일별 시가·종가를 prices 표에 덧붙임 (같은 날은 새 값으로)"""
    conn.execute("CREATE TABLE IF NOT EXISTS prices (code TEXT, date TEXT, close REAL, open REAL, "
                 "PRIMARY KEY (code, date))")
    if "open" not in {r[1] for r in conn.execute("PRAGMA table_info(prices)")}:
        conn.execute("ALTER TABLE prices ADD COLUMN open REAL")
    opens = opens or {}
    conn.executemany("INSERT OR REPLACE INTO prices (code, date, close, open) VALUES (?, ?, ?, ?)",
                     [(c, f"{d[:4]}-{d[4:6]}-{d[6:]}", v, opens.get(c, {}).get(d))
                      for c, ps in prices.items() for d, v in ps.items()])


def reports_meta_path():
    return data_dir() / "reports_last.json"


def record_reports(result):
    try:
        reports_meta_path().write_text(json.dumps(
            {"finished": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "result": result}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass


def touch_progress():
    """수집이 실제로 진행 중이라는 흔적 (멈춤 감지용). 로그 한 줄이 나올 때마다 갱신"""
    try:
        (data_dir() / "run_progress.txt").write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def run_market_policy(log=print):
    """시장 지표와 정책 소식 받기 (켜진 것만). 새 정책 소식이 있으면 알림."""
    _log = log

    def log(m=""):
        touch_progress()
        _log(m)
    touch_progress()
    out = {}
    if env("DART_MARKET", "1") != "0":
        try:
            import stock_market
            out["market"] = stock_market.sync(results_db(), ecos_key=env_shared("ECOS_API_KEY"), log=log)
        except Exception as e:
            out["market"] = f"실패: {e}"
            log(f"시장 지표 실패: {e}")
    if env("DART_VALUATION", "1") != "0":
        try:
            import stock_value
            out["valuation"] = stock_value.sync(results_db(), log=log)
        except Exception as e:
            out["valuation"] = f"실패: {e}"
            log(f"밸류에이션 실패: {e}")
        try:
            import stock_value
            out["flow"] = stock_value.sync_flow(results_db(), log=log)
        except Exception as e:
            out["flow"] = f"실패: {e}"
            log(f"순매수 실패: {e}")
        if env("DART_GURU", "1") != "0":          # 피터 린치·워렌 버핏 탭에 쓰는 연간 재무 (주 1회만 새로 받음)
            try:
                import guru
                out["guru"] = guru.sync(results_db(), log=log)
            except Exception as e:
                out["guru"] = f"실패: {e}"
                log(f"연간 재무 실패: {e}")
        if env("DART_BONDS", "1") != "0":          # 종목 화면: 전환사채·신주인수권부사채·유상증자 결정 공시 (DART, 주 1회)
            try:
                import dart_bonds
                dk = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
                if dk:
                    out["bonds"] = dart_bonds.sync(results_db(), dk, str(data_dir() / "dart_cache"), log=log)
                    if env("DART_BONDS_NOTIFY", "1") != "0":
                        bond_alerts(log)
            except Exception as e:
                out["bonds"] = f"실패: {e}"
                log(f"채권·증자 공시 실패: {e}")
        if env("DART_SHORTS", "1") != "0":        # 공매도 리포트 탭: 뉴스에서 숏셀러 보고서 기사 후보를 하루 한 번 찾음
            try:
                import shortauto
                out["shorts"] = shortauto.sync(results_db(), log=log)
            except Exception as e:
                out["shorts"] = f"실패: {e}"
                log(f"공매도 리포트 수집 실패: {e}")
        if env("DART_DERIV", "1") != "0":         # 시장 → 선물·채권 탭: 선물 시세·투자자 순매수·국채 금리 (네이버)
            try:
                import deriv_bond
                out["deriv"] = deriv_bond.sync(results_db(), log=log)
            except Exception as e:
                out["deriv"] = f"실패: {e}"
                log(f"선물·채권 실패: {e}")
        if env("DART_MOMENTUM", "1") != "0":      # 모멘텀 탭에 쓰는 일별 종가 이력 (이틀에 한 번 새로 받음)
            try:
                import momentum
                out["momentum"] = momentum.sync(results_db(), log=log)
            except Exception as e:
                out["momentum"] = f"실패: {e}"
                log(f"종가 이력 실패: {e}")
        try:    # 종합 점수를 하루 한 줄씩 기록 (점수가 오르내리는지 보려고)
            import dart_web
            out["score_hist"] = dart_web.snapshot_scores(results_db(), log=log)
            if env("DART_SCORE_NOTIFY", "1") != "0":
                score_alerts(log)
        except Exception as e:
            out["score_hist"] = f"실패: {e}"
            log(f"종합 점수 기록 실패: {e}")
        try:    # 점수표로 평가한 종목의 자동 추정(네이버 재무·DART)도 같이 갱신
            import score_auto
            conn = sqlite3.connect(results_db())
            try:
                codes = [r[0] for r in conn.execute("SELECT code FROM scorecard_stock")]
            except sqlite3.OperationalError:
                codes = []
            conn.close()
            key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
            fails = 0
            for c in codes:
                fails += len(score_auto.refresh(str(results_db()), c, dart_key=key, cache_dir=str(data_dir() / "dart_cache")))
            out["score_auto"] = {"대상": len(codes), "실패": fails}
            log(f"점수표 자동 추정: 대상 {len(codes)}개 · 실패 {fails}")
        except Exception as e:
            out["score_auto"] = f"실패: {e}"
            log(f"점수표 자동 추정 실패: {e}")
    if env("DART_KRX", "1") != "0" and krx_key_now():                 # KRX 시세·시가총액·상장주식수
        try:
            import krx_api
            out["krx"] = krx_api.sync(results_db(), krx_key_now(), log=log)
        except Exception as e:
            out["krx"] = f"실패: {e}"
            log(f"KRX 시세 실패: {e}")
    if env("DART_INDUSTRY", "1") != "0":                              # 하락 점검: 종목 → 업종 매핑 (네이버, 주 1회)
        try:
            import industry
            out["industry"] = industry.sync(results_db(), log=log)
        except Exception as e:
            out["industry"] = f"실패: {e}"
            log(f"업종 매핑 실패: {e}")
    if env("DART_ETF_SHARE", "1") != "0" and krx_key_now():           # ETF 거래대금 비중 (시장 지표)
        try:
            import etf_share
            out["etf_share"] = etf_share.sync(results_db(), krx_key_now(), log=log)
        except Exception as e:
            out["etf_share"] = f"실패: {e}"
            log(f"ETF 거래대금 비중 실패: {e}")
    if env("DART_KRX_DERIV", "1") != "0" and krx_key_now():           # KRX 파생상품·채권·금시장 (선물·채권 탭)
        try:
            import krx_deriv
            out["krx_deriv"] = krx_deriv.sync(results_db(), krx_key_now(), log=log)
        except Exception as e:
            out["krx_deriv"] = f"실패: {e}"
            log(f"KRX 파생·채권 실패: {e}")
    if env("DART_LENDING", "1") != "0" and env_shared("DATA_GO_KR_KEY"):   # 주식 대차거래(대차잔고)
        try:
            import lending
            out["lending"] = lending.sync(results_db(), env_shared("DATA_GO_KR_KEY"), log=log)
        except Exception as e:
            out["lending"] = f"실패: {e}"
            log(f"대차거래 실패: {e}")
    if env("DART_POLICY", "1") != "0":
        try:
            import stock_policy
            started = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            st = stock_policy.sync(results_db(), press_key=env_shared("DATA_GO_KR_KEY"),
                                   law_oc=env_shared("LAW_OC"), assembly_key=env_shared("ASSEMBLY_API_KEY"), log=log)
            out["policy"] = {k: v for k, v in st.items() if k != "오류"} | {"오류": len(st["오류"])}
            if not st.get("첫 수집") and env("DART_POLICY_NOTIFY", "1") != "0":
                conn = sqlite3.connect(results_db())
                conn.row_factory = sqlite3.Row
                items = stock_policy.new_items(conn, started)
                conn.close()
                if items:
                    lines = [f"[{', '.join(json.loads(i['topics'] or '[]')[:2])}] {i['title'][:60]}" for i in items[:8]]
                    url = env("DASHBOARD_URL")
                    try:
                        notify(f"주식 정책 소식 {len(items)}건", "\n".join(lines) + (f"\n…외 {len(items) - 8}건" if len(items) > 8 else ""),
                               click=(url.rstrip("/") + "/policy") if url else "", tags=("scroll",))
                    except Exception as e:
                        log(f"정책 알림 실패: {e}")
        except Exception as e:
            out["policy"] = f"실패: {e}"
            log(f"정책 소식 실패: {e}")
    if env("DART_EARNINGS", "1") != "0":        # 투자 사이클의 '기업 실적 방향': 시총 상위 종목 합산 영업이익·컨센서스 (네이버, 주 1회)
        try:
            import earnings_pulse
            out["earnings"] = earnings_pulse.sync(results_db(), log=log)
        except Exception as e:
            out["earnings"] = f"실패: {e}"
            log(f"실적 받기 실패: {e}")
    if env("DART_CONC", "1") != "0":            # 시장 화면 '코스피 쏠림': 시총 상위 종목 비중·변동성 (네이버, 하루 1회)
        try:
            import concentration
            out["concentration"] = concentration.sync(results_db(), log=log)
        except Exception as e:
            out["concentration"] = f"실패: {e}"
            log(f"코스피 쏠림 받기 실패: {e}")
    if env("DART_LASTPX", "1") != "0":          # 종목 목록의 '최근 종가'·테마 흐름: 전 종목 목록을 한 번 훑어 종가·거래대금·테마 등락률 저장 (6시간에 한 번)
        try:
            import theme_flow
            c_ = sqlite3.connect(results_db())
            try:
                out["theme_flow"] = theme_flow.collect_if_due(c_, log=log)
            finally:
                c_.close()
        except Exception as e:
            out["theme_flow"] = f"실패: {e}"
            log(f"테마 흐름 받기 실패: {e}")
    if env("DART_BIGMONEY", "1") != "0":        # 시장 화면 '큰 자금': 선물·현물 투자자별 순매수 (네이버, 최근 며칠만 가볍게)
        try:
            import big_money
            c_ = sqlite3.connect(results_db())
            try:
                out["big_money"] = big_money.run(c_, days=7, log=log)
            finally:
                c_.close()
        except Exception as e:
            out["big_money"] = f"실패: {e}"
            log(f"큰 자금 받기 실패: {e}")
    if env("DART_BIGMONEY", "1") != "0":        # CFTC COT: 주 1회 나오는 자료라 요청 한 번(최근 8주)만
        try:
            import cftc_cot
            c_ = sqlite3.connect(results_db())
            try:
                out["cot"] = cftc_cot.run(c_, weeks=8, log=log)
            finally:
                c_.close()
        except Exception as e:
            out["cot"] = f"실패: {e}"
            log(f"COT 받기 실패: {e}")
    if env("DART_MKT_ALERT", "1") != "0":       # 코스피 낙폭·변동성 단계가 바뀌면 푸시 알림 (상태가 바뀔 때만)
        try:
            import market_alert
            c_ = sqlite3.connect(results_db())
            try:
                ms = market_alert.check(c_)
            finally:
                c_.close()
            if ms:
                url = env("DASHBOARD_URL")
                notify("시장 경보: " + " · ".join(t for t, _ in ms), "\n".join(b for _, b in ms),
                       click=(url.rstrip("/") + "/crash") if url else "", tags=("warning",))
            out["market_alert"] = f"{len(ms)}건"
        except Exception as e:
            out["market_alert"] = f"실패: {e}"
            log(f"시장 경보 실패: {e}")
    if env("DART_BRIEF", "0") == "1":           # (선택) 하루 한 번 시장 요약 푸시 — 코스피 낙폭·변동성·국민연금 경계
        try:
            import market_alert
            c_ = sqlite3.connect(results_db())
            try:
                c_.execute("CREATE TABLE IF NOT EXISTS mkt_alert_state (key TEXT PRIMARY KEY, state INTEGER, text TEXT, updated TEXT)")
                last = c_.execute("SELECT updated FROM mkt_alert_state WHERE key='brief'").fetchone()
                today_ = dt.date.today().isoformat()
                if not last or last[0] != today_:
                    lines = market_alert.brief(c_)
                    if lines:
                        url = env("DASHBOARD_URL")
                        notify("오늘의 시장 요약", "\n".join(lines), click=(url.rstrip("/") + "/crash") if url else "", tags=("chart_with_downwards_trend",))
                    c_.execute("INSERT OR REPLACE INTO mkt_alert_state VALUES ('brief',0,'',?)", (today_,))
                    c_.commit()
                    out["brief"] = f"{len(lines)}줄"
            finally:
                c_.close()
        except Exception as e:
            out["brief"] = f"실패: {e}"
            log(f"시장 요약 실패: {e}")
    if env("DART_HALT", "1") != "0":            # 거래정지 종목 목록 (네이버, 하루 1회·가벼움): 아이디어 화면에서 '거래정지 제외'로 거름
        try:
            import trade_halt
            n_ = trade_halt.sync(str(results_db()), log=log)
            out["halt"] = "오늘 받음" if n_ < 0 else f"거래정지 {n_}개"
        except Exception as e:
            out["halt"] = f"실패: {e}"
            log(f"거래정지 목록 실패: {e}")
    if env("DART_PICKS", "1") != "0":           # 투자처 탭: 오늘의 단기·중기·장기 선정을 기록해 두고 나중에 성과를 보여 줌
        try:
            ok_, why_ = picks_snapshot()
            out["picks"] = why_ if ok_ else f"실패: {why_}"
        except Exception as e:
            out["picks"] = f"실패: {e}"
    if env("DART_WORLD", "1") != "0":           # 해외 증시(미국·일본·중국·유럽) 지수: 투자 사이클 비교용 (종목은 해외 증시 탭 버튼으로)
        try:
            import world_markets
            wc = sqlite3.connect(results_db())
            try:
                out["world"] = world_markets.sync_indexes(wc, log=log)
            finally:
                wc.close()
        except Exception as e:
            out["world"] = f"실패: {e}"
            log(f"해외 지수 실패: {e}")
    if env("DART_THEMES", "1") != "0":          # 법안 → 기업 짐작에 쓰는 테마(265개) → 종목 (네이버, 주 1회)
        try:
            import theme_map
            out["themes"] = theme_map.sync(results_db(), log=log)
        except Exception as e:
            out["themes"] = f"실패: {e}"
            log(f"테마 받기 실패: {e}")
    if env("DART_BILL_FEED", "1") != "0":       # 국회 발의법률안 최근 것 전체 (법안 조회 탭)
        try:
            import bill_feed
            out["bill_feed"] = bill_feed.sync(results_db(), env_shared("ASSEMBLY_API_KEY"), log=log)
        except Exception as e:
            out["bill_feed"] = f"실패: {e}"
            log(f"법안 목록 받기 실패: {e}")
    if env("DART_LEGIS", "1") != "0":           # 아이디어 → 입법 영향 기업: 제안이유·공포일·영향 기업을 미리 계산해 저장
        try:
            import legis
            try:
                per = int(env("DART_BILL_TEXT_PER_RUN", "100") or 100)
            except ValueError:
                per = 100
            res = {}
            if per > 0:
                res["제안이유"] = legis.fetch_texts(results_db(), per, log=log)
            res["공포일"] = legis.sync_promul(results_db(), env_shared("LAW_OC"), log=log)
            res["영향 기업"] = legis.refresh_cache(results_db(), log=log)
            res["관심 종목 알림"] = legis_watch_notify(log)
            out["legis"] = res
        except Exception as e:
            out["legis"] = f"실패: {e}"
            log(f"입법 영향 계산 실패: {e}")
    if env("DART_BILL_WATCH", "1") != "0":     # 법안 ↔ 종목 감시 규칙: 국회 법안을 받아 연결하고 연결 종목 주가를 받음
        try:
            out["bill_watch"] = bill_watch_run(log)
        except Exception as e:
            out["bill_watch"] = f"실패: {e}"
            log(f"법안 감시 실패: {e}")
    try:            # 하락 점검 신호등을 하루 한 줄 기록하고, 새로 켜지거나 꺼진 신호가 있으면 알림
        out["lights"] = lights_alerts(log)
    except Exception as e:
        out["lights"] = f"실패: {e}"
        log(f"신호등 기록 실패: {e}")
    try:            # 화면(입법 영향 탭)에서 '마지막 수집이 무엇을 했나'를 볼 수 있게 결과를 적어 둠
        (data_dir() / "market_run.json").write_text(json.dumps(
            {"when": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "out": out}, ensure_ascii=False, default=str), encoding="utf-8")
    except OSError:
        pass
    return out


def legis_watch_notify(log=print):
    """관심 종목에 영향을 주는 법안의 새 등장·단계 진행·공포 소식을 ntfy로 (처음 등록한 직후 첫 계산은 조용히)"""
    import legis
    msgs = legis.watch_alerts(str(results_db()), log=log)
    if msgs and env("DART_LEGIS_NOTIFY", "1") != "0":
        url = env("DASHBOARD_URL")
        lines = msgs[:7] + ([f"…외 {len(msgs) - 7}건"] if len(msgs) > 7 else [])
        try:
            notify(f"관심 종목 입법 소식 {len(msgs)}건", "\n".join(lines), click=(url.rstrip("/") + "/ideas?t=legis&w=1&f=1") if url else "", tags=("scroll",))
        except Exception as e:
            log(f"관심 종목 입법 알림 실패: {e}")
    return len(msgs)


def event_action(action, form):
    """이벤트 테마 탭의 버튼들: 기록 추가·삭제, 주가 받기. (성공 여부, 한 줄 안내)"""
    import event_themes as et

    def one(k):
        return (form.get(k) or "").strip()
    conn = sqlite3.connect(results_db())
    try:
        et.ensure(conn)
        if action == "add":
            return et.add(conn, one("d"), one("event_id"), one("title"), one("note"))
        if action == "del":
            conn.execute("DELETE FROM event_log WHERE id=?", (one("id") or 0,))
            conn.commit()
            return True, "기록을 지웠어요."
        if action == "px":
            import bill_watch
            codes = [c.strip() for c in one("codes").split(",") if re.fullmatch(r"\d{6}", c.strip())][:12]
            if not codes:
                return False, "받을 종목이 없어요."
            ok_n, bad = 0, []
            for code in codes:
                try:
                    bill_watch.ensure_stock(conn, code, "")
                    bill_watch.refresh_prices(conn, code, force=True)
                    ok_n += 1
                except Exception as e:
                    bad.append(f"{code}({type(e).__name__})")
            return ok_n > 0, f"{ok_n}종목 주가를 받았어요" + (f" · 실패 {', '.join(bad)}" if bad else "")
        return False, "알 수 없는 동작이에요."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        conn.close()


def legis_action(action, form):
    """입법 영향 탭·법안 상세의 버튼들: 관심 종목 추가·삭제·가져오기, 후보 제외·추가·되돌리기. (성공 여부, 한 줄 안내)"""
    import legis
    import dart_web

    def one(k):
        return (form.get(k) or "").strip()

    def pick_stock(conn, raw):
        hits = dart_web.resolve_stock(conn, raw)
        if not hits:
            return None, f"'{raw}' 종목을 못 찾았어요. 6자리 코드로 넣어 보세요."
        exact = [h for h in hits if (h[1] or "").replace(" ", "") == raw.replace(" ", "")]
        if len(hits) > 1 and not exact:
            return None, "여러 종목이 맞아요: " + ", ".join(f"{n}({c})" for c, n in hits[:6]) + " — 6자리 코드로 넣어 주세요."
        code, name = (exact or hits)[0]
        if not name:                                  # 이름을 못 찾았으면 테마·업종 자료의 이름으로
            import theme_map
            name = theme_map.load(conn)["이름"].get(code, "")
        return (code, name), ""
    conn = sqlite3.connect(results_db())
    try:
        legis.ensure(conn)
        now = dt.date.today().isoformat()
        if action == "watch_add":
            raws = [x.strip() for x in one("stock").replace("，", ",").split(",") if x.strip()]
            if not raws:
                return False, "종목 이름이나 코드를 넣어 주세요."
            added = []
            for raw in raws:
                st, why = pick_stock(conn, raw)
                if not st:
                    return False, why
                conn.execute("INSERT OR IGNORE INTO legis_watch (code, name, added, baselined) VALUES (?,?,?,0)", (st[0], st[1], now))
                added.append(st[1] or st[0])
            conn.commit()
            return True, f"관심 종목에 추가했어요: {', '.join(added)} (지금까지의 법안은 알리지 않고, 새로 생기거나 단계가 바뀔 때부터 알려요)"
        if action == "watch_del":
            conn.execute("DELETE FROM legis_watch WHERE code=?", (one("code"),))
            conn.commit()
            return True, "관심 종목에서 뺐어요."
        if action == "watch_import":
            names = dart_web.known_names(conn)
            codes = []
            try:
                codes += [r[0] for r in conn.execute("SELECT code FROM scorecard_stock")]
            except sqlite3.OperationalError:
                pass
            try:
                codes += [r[0] for r in conn.execute("SELECT DISTINCT code FROM bill_links")]
            except sqlite3.OperationalError:
                pass
            n = 0
            for code in dict.fromkeys(codes):
                cur = conn.execute("INSERT OR IGNORE INTO legis_watch (code, name, added, baselined) VALUES (?,?,?,0)", (code, names.get(code, ""), now))
                n += cur.rowcount
            conn.commit()
            return True, f"'내 종목 점수'와 법안 감시 종목에서 {n}개를 관심 종목으로 가져왔어요." if n else "새로 가져올 종목이 없어요 (내 종목 점수에서 종목을 평가하면 여기로 가져올 수 있어요)."
        if action == "px_bill":
            import bill_watch
            codes = [c.strip() for c in one("codes").split(",") if c.strip()][:8]
            if not codes:
                return False, "받을 종목이 없어요."
            ok_n, bad = 0, []
            for code in codes:
                try:
                    bill_watch.ensure_stock(conn, code, "")
                    bill_watch.refresh_prices(conn, code, force=True)
                    ok_n += 1
                except Exception as e:
                    bad.append(f"{code}({type(e).__name__})")
            return (ok_n > 0), f"{ok_n}종목 주가를 받았어요" + (f" · 실패 {', '.join(bad)}" if bad else "")
        if action in ("fb_no", "fb_yes", "fb_del"):
            scope, ref = one("scope"), one("ref")
            if scope not in ("concept", "bill") or not ref:
                return False, "대상을 알 수 없어요."
            if action == "fb_del":
                conn.execute("DELETE FROM legis_feedback WHERE scope=? AND ref=? AND code=?", (scope, ref, one("code")))
                conn.commit()
                return True, "수정을 되돌렸어요."
            if action == "fb_yes":
                st, why = pick_stock(conn, one("stock"))
                if not st:
                    return False, why
                code, name = st
            else:
                code, name = one("code"), one("name")
                if not code:
                    return False, "기업을 알 수 없어요."
            conn.execute("INSERT OR REPLACE INTO legis_feedback VALUES (?,?,?,?,?,?)", (scope, ref, code, name, "yes" if action == "fb_yes" else "no", now))
            conn.commit()
            where = f"분야 '{ref}'의 모든 법안" if scope == "concept" else "이 법안"
            return True, f"{name or code}: {where}에서 {'후보에 추가' if action == 'fb_yes' else '후보에서 제외'}했어요."
        return False, "알 수 없는 동작이에요."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        conn.close()


_LEGIS_JOB = {"thread": None}


def legstudy_run():
    """입법 주가 분석의 '받고 분석하기': 과거 법안·기업 연결·주가·계산을 별도 프로세스(낮은 우선순위)로. (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "legstudy_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "legstudy.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "legis-study"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": n, "state": "wait", "msg": ""} for n in __import__("legis_study").STEPS]},
                                     ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "시작했어요 (별도 프로세스, 화면은 그대로 쓸 수 있어요). 과거 법안·주가를 받느라 처음에는 20~40분 걸릴 수 있어요."


def picks_snapshot():
    """투자처 탭의 '오늘 선정 기록하기': 단기·중기·장기 상위 15를 그날 종가와 함께 기록 → (성공 여부, 안내)"""
    import dart_web
    import picks
    conn = sqlite3.connect(results_db())
    conn.row_factory = sqlite3.Row
    try:
        dart_web._PICKS["v"] = None
        res, _flags, _phase = dart_web.rank_picks(conn)
        top = {h: [(c, n, r["score"]) for c, n, r in lst[:15]] for h, lst in res.items()}
        closes = {}
        for lst in top.values():
            for c, _n, _s in lst:
                ser = dart_web.price_map(conn, c)
                v = ser[-1][1] if ser else dart_web.close_any(conn, c)
                if v:
                    closes[c] = v
        n = picks.snapshot(conn, top, closes)
        return True, f"선정 {n}건을 기록했어요." if n else "선정할 종목이 없어요 (재무제표 분석·시장 수집을 먼저 해 주세요)."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        conn.close()


def foreign_run():
    """시장 화면의 '외국인 지분 받기': 종목마다 외국인 보유율을 받아 시총 가중으로 시장 전체 외국인 지분을 계산. 별도 프로세스(낮은 우선순위). (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "foreign_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "foreign.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "foreign-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    return True, "외국인 지분 계산을 시작했어요. 종목이 많아 10분쯤 걸려요."


def bigmoney_run():
    """시장 화면의 '큰 자금 받기': 코스피200 선물·코스피·코스닥 투자자별 순매수를 최근 130일 받음. 별도 프로세스. (성공 여부, 안내)"""
    import subprocess
    import legis
    st = legis.read_status(str(data_dir() / "bigmoney_status.json"))
    if st and st.get("running"):
        return False, "이미 진행 중이에요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "bigmoney.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "bigmoney-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    return True, "큰 자금 받기를 시작했어요. 최근 130일을 받아서 1~2분 걸려요."


def cot_run():
    """시장 화면의 'COT 받기': CFTC 금융선물 투자자 유형별 포지션을 바로 받음 (요청 한 번이라 이 프로세스에서). (성공 여부, 안내)"""
    import cftc_cot
    conn = sqlite3.connect(results_db())
    try:
        n = cftc_cot.run(conn, log=lambda m: print(m, flush=True))
        return True, f"COT {n}줄을 받았어요."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:160]}"
    finally:
        conn.close()


def f13_run():
    """시장 화면의 '13F 받기': 고른 펀드들의 최근 두 분기 13F를 SEC에서 받음. 별도 프로세스. (성공 여부, 안내)"""
    import subprocess
    import legis
    st = legis.read_status(str(data_dir() / "f13_status.json"))
    if st and st.get("running"):
        return False, "이미 진행 중이에요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "f13.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "f13-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    return True, "13F 받기를 시작했어요. 펀드마다 요청 몇 번이라 1~2분 걸려요."


def cmd_f13_sync(args):
    """(서버 내부용) f13_run()이 띄우는 별도 프로세스"""
    import sec_13f
    funds = sec_13f.parse_funds(env("SEC_13F_FUNDS"))
    ua = env("SEC_USER_AGENT", "OpenDartDashboard/1.0 (personal research)")
    sec_13f.run_job(str(results_db()), str(data_dir() / "f13_status.json"), funds, ua, log=lambda m: print(m, flush=True))
    return 0


def themeflow_run():
    """아이디어 → 메가트렌드 흐름의 '지금 받기': 종목 목록·테마 등락률을 받아 저장. 별도 프로세스. (성공 여부, 안내)"""
    import subprocess
    import legis
    st = legis.read_status(str(data_dir() / "themeflow_status.json"))
    if st and st.get("running"):
        return False, "이미 진행 중이에요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "themeflow.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "themeflow-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    return True, "테마 흐름 받기를 시작했어요. 종목 목록 80쪽 안팎이라 1분쯤 걸려요."


def cmd_themeflow_sync(args):
    """(서버 내부용) themeflow_run()이 띄우는 별도 프로세스"""
    import theme_flow
    theme_flow.run_job(str(results_db()), str(data_dir() / "themeflow_status.json"), log=lambda m: print(m, flush=True))
    return 0


def cmd_bigmoney_sync(args):
    """(서버 내부용) bigmoney_run()이 띄우는 별도 프로세스"""
    import big_money
    big_money.run_job(str(results_db()), str(data_dir() / "bigmoney_status.json"), log=lambda m: print(m, flush=True))
    return 0


def cmd_foreign_sync(args):
    """(서버 내부용) foreign_run()이 띄우는 별도 프로세스"""
    import foreign_total
    foreign_total.run_job(str(results_db()), str(data_dir() / "foreign_status.json"), log=lambda m: print(m, flush=True))
    return 0


def dispute_refresh(form):
    """종목 상세의 '이 종목 지분 다시 받기': 그 종목의 지분 구조(최대주주 현황·5% 보고·정기보고서 표)를 DART에서 바로 다시 받아 다시 판정. (성공 여부, 안내)"""
    import dispute
    code = (form.get("code") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return False, "종목을 알 수 없어요."
    key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
    if not key:
        return False, "DART_API_KEY가 없어요. 설정에서 DART 키를 먼저 넣어 주세요."
    try:
        lv = dispute.refresh_one(str(results_db()), key, code)
    except Exception as e:
        return False, f"다시 받지 못했어요: {type(e).__name__}: {str(e)[:120]}"
    return True, f"{code} 지분을 DART에서 다시 받았어요 → " + (f"판정 {lv}" if lv else "지금 규칙에서는 분쟁으로 안 올라와요")


def dispute_reset():
    """지분분쟁 결과를 모두 지우고 처음부터 다시 분석 (판정·공시 신호·지분 구조 저장분·5% 보유자 목록). 내가 정한 역할·제외는 남김. (성공 여부, 안내)"""
    import dispute
    import legis
    st = legis.read_status(str(data_dir() / "dispute_status.json"))
    if st and st.get("running"):
        return False, "분석이 진행 중이에요. 끝난 뒤에 눌러 주세요."
    conn = sqlite3.connect(results_db())
    try:
        dispute.ensure(conn)
        n = conn.execute("SELECT COUNT(*) FROM dispute_state").fetchone()[0]
        for t in ("dispute_state", "dispute_event", "dispute_struct", "dispute_holder"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM dispute_meta WHERE key='scanned'")
        conn.commit()
    finally:
        conn.close()
    ok, why = dispute_run()
    return ok, f"예전 판정 {n}개를 모두 지웠어요. " + (why if ok else "그리고 " + why)


def dispute_tag(form):
    """지분분쟁 종목 상세에서 보유자의 역할(우호·중립·도전자)을 직접 정하기. role이 비어 있으면 해제. (성공 여부, 안내)"""
    import dispute
    code = (form.get("code") or "").strip()
    name = (form.get("name") or "").strip()[:80]
    role = (form.get("role") or "").strip()
    if not re.fullmatch(r"\d{6}", code) or not (name or form.get("role") == "exclude"):
        return False, "종목이나 보유자를 알 수 없어요."
    if role not in ("", "ally", "neutral", "challenger", "exclude", "ignore"):
        return False, "알 수 없는 역할이에요."
    if role == "exclude":
        name = "*"
    conn = sqlite3.connect(results_db())
    try:
        dispute.ensure(conn)
        pct = None
        try:
            pct = float((form.get("pct") or "").replace("%", "").strip()) if (form.get("pct") or "").strip() else None
            if pct is not None and not (0 < pct <= 100):
                return False, "지분은 0~100 사이 숫자로 넣어 주세요."
        except ValueError:
            return False, "지분은 숫자로 넣어 주세요."
        if role:
            conn.execute("INSERT OR REPLACE INTO dispute_tag (code, name, role, updated, pct) VALUES (?,?,?,?,?)", (code, name, role, dt.date.today().isoformat(), pct))
            if role == "exclude":
                conn.execute("DELETE FROM dispute_state WHERE code=?", (code,))          # 바로 목록에서 사라지게
        else:
            conn.execute("DELETE FROM dispute_tag WHERE code=? AND name=?", (code, name))
        conn.commit()
    finally:
        conn.close()
    if role == "exclude":
        return True, "이 종목을 분쟁에서 뺐어요. 목록에서 사라졌고 다음 분석에서도 제외돼요."
    lab = {"ally": "우호", "neutral": "중립(캐스팅보트)", "challenger": "도전자", "ignore": "무시(지분 아님)", "": "자동 판단"}[role]
    return True, f"{name}을(를) {lab}(으)로 정했어요. 다음 '지분분쟁 분석'부터 반영돼요."


def float_run():
    """품절주 탭의 '유통주식 계산하기': 종목 목록(네이버)과 최대주주 지분·자기주식·5% 보유자(DART)를 별도 프로세스로 받아 계산. (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "float_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."
    if not (read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")):
        return False, "DART_API_KEY가 없어요. 설정에서 DART 키를 먼저 넣어 주세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "float.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "float-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    return True, "전 종목 지분 스캔을 시작했어요(품절주·분쟁 후보에 같이 쓰여요). 처음엔 종목이 많아 시간이 걸려요(여러 번 나눠 이어서 받아요)."


def cmd_float_sync(args):
    """(서버 내부용) float_run()이 띄우는 별도 프로세스"""
    import float_stock
    key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
    float_stock.run_job(str(results_db()), key, str(data_dir() / "float_status.json"), log=lambda m: print(m, flush=True))
    return 0


def dispute_run():
    """지분분쟁 탭의 '공시 훑고 분석하기': DART 공시에서 분쟁 신호를 찾고 종목별 단계를 판정. 별도 프로세스(낮은 우선순위). (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "dispute_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."
    if not (read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")):
        return False, "DART_API_KEY가 없어요. 설정에서 DART 키를 먼저 넣어 주세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "dispute.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "dispute-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": "공시 훑기", "state": "run", "msg": "시작"}, {"name": "종목별 단계 판정·지분 구조", "state": "wait", "msg": ""}]}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "시작했어요 (별도 프로세스). 처음에는 최근 120일을 훑어서 몇 분 걸리고, 다음부터는 새로 나온 것만 봐요."


def send_dispute_alerts():
    """분쟁 단계가 새로 '시작'·'치열'이 된 종목을 푸시로 알림 (같은 판정은 한 번만)"""
    conn = sqlite3.connect(results_db())
    try:
        rows = conn.execute("SELECT code, name, level, score, payload, updated FROM dispute_state WHERE level IN ('치열','시작') AND (prev_level IS NULL OR prev_level != level) "
                            "AND (alerted IS NULL OR alerted != updated) ORDER BY score DESC").fetchall()
    except sqlite3.Error:
        conn.close()
        return 0
    try:
        if not rows:
            return 0
        url = env("DASHBOARD_URL")
        lines = []
        for code, nm, lv, sc, pl, up in rows[:8]:
            try:
                last = (json.loads(pl).get("ev") or {}).get("last", "")
            except ValueError:
                last = ""
            lines.append(f"[{lv}] {nm}({code}) 최근 신호 {last}")
        notify(f"지분분쟁 {len(rows)}건", "\n".join(lines) + (f"\n…외 {len(rows) - 8}건" if len(rows) > 8 else ""), click=(url.rstrip("/") + "/ideas?t=dispute") if url else "", tags=("crossed_swords",))
        conn.executemany("UPDATE dispute_state SET alerted=? WHERE code=?", [(r[5], r[0]) for r in rows])
        conn.commit()
        return len(rows)
    except Exception as e:
        print(f"지분분쟁 알림 실패: {e}", flush=True)
        return 0
    finally:
        conn.close()


def cmd_dispute_sync(args):
    """(서버 내부용) dispute_run()이 띄우는 별도 프로세스"""
    import dispute
    key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
    dispute.run_job(str(results_db()), key, str(data_dir() / "dispute_status.json"), log=lambda m: print(m, flush=True))
    if env("DART_DISPUTE_ALERT", "0") == "1":
        send_dispute_alerts()
    return 0


def world_run():
    """해외 증시 탭의 '받고 분석하기': 해외 지수(2005~)와 대표 종목 재무·주가·증권사 목표가를 별도 프로세스로. (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "world_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "world.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "world-sync"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": "해외 지수·대표 종목·다자산 받기 (네이버)", "state": "run", "msg": "시작"}]}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "시작했어요 (별도 프로세스). 지수는 10초쯤, 종목은 몇 분 걸려요."


def cmd_world_sync(args):
    """(서버 내부용) world_run()이 띄우는 별도 프로세스"""
    import world_markets
    status = str(data_dir() / "world_status.json")
    st = {"running": True, "pid": os.getpid(), "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
          "steps": [{"name": "해외 지수 받기 (2005~)", "state": "run", "msg": ""}, {"name": "대표 종목 받기 (재무·주가·목표가)", "state": "wait", "msg": ""}, {"name": "다자산 ETF 받기 (채권·금·원자재·리츠·달러·가상자산 등)", "state": "wait", "msg": ""}]}

    def save():
        try:
            Path(status).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    save()
    conn = sqlite3.connect(results_db())
    try:
        try:
            n = world_markets.sync_indexes(conn, log=lambda m: print(m, flush=True))
            st["steps"][0].update(state="ok", msg=f"{n}개 지수")
        except Exception as e:
            st["steps"][0].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:120]}")
        st["steps"][1]["state"] = "run"
        save()
        try:
            n = world_markets.sync_stocks(conn, log=lambda m: print(m, flush=True))
            st["steps"][1].update(state="ok", msg=f"{n}개 종목 새로 받음 (6일 안에 받은 것은 건너뜀)")
        except Exception as e:
            st["steps"][1].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:120]}")
        st["steps"][2]["state"] = "run"
        save()
        try:
            n = world_markets.sync_assets(conn, log=lambda m: print(m, flush=True))
            st["steps"][2].update(state="ok", msg=f"{n}개 자산")
        except Exception as e:
            st["steps"][2].update(state="fail", msg=f"{type(e).__name__}: {str(e)[:120]}")
    finally:
        conn.close()
    st["running"] = False
    st["finished"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save()
    return 0


def fin_action(action, form):
    """재무제표 분석 탭: 내 후보 담기·빼기. (성공 여부, 한 줄 안내)"""
    import fin_analyzer
    code = (form.get("code") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return False, "종목을 알 수 없어요."
    conn = sqlite3.connect(results_db())
    try:
        fin_analyzer.ensure(conn)
        if action == "pick":
            conn.execute("INSERT OR IGNORE INTO fin_pick VALUES (?,?)", (code, dt.date.today().isoformat()))
            conn.commit()
            return True, f"{code}를 내 후보에 담았어요."
        if action == "px":
            import bill_watch
            try:
                bill_watch.ensure_stock(conn, code, "")
                n = bill_watch.refresh_prices(conn, code, force=True)
            except Exception as e:
                return False, f"주가를 못 받았어요: {type(e).__name__}"
            return True, f"{code} 주가 {n:,}일치를 받았어요."
        if action == "unpick":
            conn.execute("DELETE FROM fin_pick WHERE code=?", (code,))
            conn.commit()
            return True, f"{code}를 내 후보에서 뺐어요."
        return False, "알 수 없는 동작이에요."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        conn.close()


def fin_run():
    """재무제표 분석기의 '받고 분석하기': 종목마다 최근 정기보고서(DART 전체 재무제표)를 받아 지표·점수를 계산. 별도 프로세스(낮은 우선순위). (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "fin_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."
    if not (read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")):
        return False, "DART_API_KEY가 없어요. 설정에서 DART 키를 먼저 넣어 주세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "fin.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "fin-analyze"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": "재무제표 받기·분석 (DART)", "state": "run", "msg": "시작"}]}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "시작했어요 (별도 프로세스, 화면은 그대로 쓸 수 있어요). 종목당 몇 초씩이라 400종목이면 5~10분쯤 걸려요."


def fin_clue_run():
    """재무제표 분석 탭의 '공시 단서 받기': 감사의견·직원·배당·내부자 거래·본문(연구개발·특허·재고·수주잔고·위험 문구)을 별도 프로세스로. (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "fin_clue_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 진행 중이에요. 아래 진행 상황을 확인하세요."
    if not (read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")):
        return False, "DART_API_KEY가 없어요. 설정에서 DART 키를 먼저 넣어 주세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "fin_clue.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "fin-clues"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()
    try:
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": "공시 단서 받기", "state": "run", "msg": "시작"}]}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "시작했어요 (별도 프로세스). 종목당 공시 원문까지 받아서 400종목이면 30분 안팎 걸릴 수 있어요."


def cmd_fin_clues(args):
    """(서버 내부용) fin_clue_run()이 띄우는 별도 프로세스"""
    import fin_clues
    key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
    fin_clues.run_job(str(results_db()), key, str(data_dir() / "dart_cache"), str(data_dir() / "fin_clue_status.json"), log=lambda m: print(m, flush=True))
    return 0


def send_fin_alerts():
    """재무제표 점수가 크게 바뀐 종목(fin_alert, 아직 안 보낸 것)을 푸시로 알림"""
    conn = sqlite3.connect(results_db())
    try:
        rows = conn.execute("SELECT rowid, code, name, text FROM fin_alert WHERE sent=0 ORDER BY created, rowid").fetchall()
    except sqlite3.Error:
        conn.close()
        return 0
    try:
        if not rows:
            return 0
        url = env("DASHBOARD_URL")
        lines = [f"{n or c}: {t}" for _, c, n, t in rows[:8]]
        notify(f"재무제표 점수 변화 {len(rows)}건", "\n".join(lines) + (f"\n…외 {len(rows) - 8}건" if len(rows) > 8 else ""),
               click=(url.rstrip("/") + "/ideas?t=fin") if url else "", tags=("bar_chart",))
        conn.executemany("UPDATE fin_alert SET sent=1 WHERE rowid=?", [(r[0],) for r in rows])
        conn.commit()
        return len(rows)
    except Exception as e:
        print(f"점수 변화 알림 실패: {e}", flush=True)
        return 0
    finally:
        conn.close()


def cmd_fin_analyze(args):
    """(서버 내부용) fin_run()이 띄우는 별도 프로세스"""
    import fin_analyzer
    key = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
    try:
        limit = int(env("DART_FIN_LIMIT", "400") or 400)
    except ValueError:
        limit = 400
    fin_analyzer.run_job(str(results_db()), key, str(data_dir() / "dart_cache"), str(data_dir() / "fin_status.json"), limit=limit, log=lambda m: print(m, flush=True))
    if env("DART_FIN_ALERT", "1") != "0":
        send_fin_alerts()
    return 0


def cmd_legis_study(args):
    """(서버 내부용) legstudy_run()이 띄우는 별도 프로세스"""
    import legis_study
    legis_study.run_all(str(results_db()), env_shared("ASSEMBLY_API_KEY"), str(data_dir() / "legstudy_status.json"), log=lambda m: print(m, flush=True),
                        law_oc=env_shared("LAW_OC"))
    return 0


def legis_prepare():
    """입법 영향 탭의 '지금 준비하기': 테마·업종 → 국회 법안 목록 → 제안이유 → 공포일 → 영향 기업 계산을 **별도 프로세스(낮은 우선순위)**로 돌림.
    대시보드 안에서 돌리면 작은 서버에서 화면이 멈추고, 대시보드가 재시작될 때 같이 죽기 때문. (성공 여부, 안내)"""
    import subprocess
    import legis
    status = data_dir() / "legis_status.json"
    st = legis.read_status(str(status))
    if st and st.get("running"):
        return False, "이미 준비하는 중이에요. 아래 진행 상황을 확인하세요."

    def lower_priority():
        try:
            os.nice(10)
        except OSError:
            pass
    try:
        logf = open(data_dir() / "legis_prepare.log", "ab")
        proc = subprocess.Popen([sys.executable, str(ROOT / "dart_server.py"), "legis-prepare"], cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=lower_priority)
    except Exception as e:
        return False, f"준비를 시작하지 못했어요: {type(e).__name__}: {str(e)[:100]}"
    threading.Thread(target=proc.wait, daemon=True).start()      # 끝나면 회수해서 좀비가 남지 않게
    try:      # 프로세스가 상태 파일을 쓰기 전에도 '진행 중'으로 보이게 먼저 적어 둠
        status.write_text(json.dumps({"running": True, "pid": proc.pid, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished": "",
                                      "steps": [{"name": n, "state": "wait", "msg": ""} for n in ("테마·업종 자료", "국회 법안 목록", "제안이유 본문", "공포일(법제처)", "영향 기업 계산")]},
                                     ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, "준비를 시작했어요 (별도 프로세스, 화면은 그대로 쓸 수 있어요). 처음에는 테마·업종을 받느라 5~8분 걸려요."


def cmd_legis_prepare(args):
    """(서버 내부용) legis_prepare()가 띄우는 별도 프로세스"""
    import legis
    legis.prepare(str(results_db()), env_shared("ASSEMBLY_API_KEY"), env_shared("LAW_OC"), str(data_dir() / "legis_status.json"), log=lambda m: print(m, flush=True))
    return 0


def bill_watch_run(log=print):
    """법안 감시를 지금 돌리고, 새 연결·새 단계가 있으면 알림 → 요약 dict"""
    import bill_feed
    import bill_watch
    try:
        feed = bill_feed.sync(results_db(), env_shared("ASSEMBLY_API_KEY"), log=log)
    except Exception as e:
        feed = {"실패": str(e)[:60]}
    res = bill_watch.sync(results_db(), env_shared("ASSEMBLY_API_KEY"), log=log)
    res["목록"] = feed
    msgs = res.pop("알림", [])
    if msgs and env("DART_BILL_NOTIFY", "1") != "0":
        url = env("DASHBOARD_URL")
        lines = msgs[:6] + ([f"…외 {len(msgs) - 6}건"] if len(msgs) > 6 else [])
        try:
            notify(f"관심 법안 소식 {len(msgs)}건", "\n".join(lines), click=(url.rstrip("/") + "/bills") if url else "", tags=("scroll",))
        except Exception as e:
            log(f"관심 법안 알림 실패: {e}")
    res["알림 수"] = len(msgs)
    return res


def bills_action(action, form):
    """법안·종목 화면의 버튼들: (성공 여부, 한 줄 안내). form은 {필드: 값 문자열}"""
    import bill_watch
    import dart_web

    def one(v):
        return (form.get(v) or "").strip()

    def pick_stock(conn, raw):
        hits = dart_web.resolve_stock(conn, raw)
        if not hits:
            return None, f"'{raw}' 종목을 못 찾았어요. 6자리 코드로 넣어 보세요."
        exact = [h for h in hits if (h[1] or "").replace(" ", "") == raw.replace(" ", "")]
        if len(hits) > 1 and not exact:
            return None, "여러 종목이 맞아요: " + ", ".join(f"{n}({c})" for c, n in hits[:6]) + " — 6자리 코드로 넣어 주세요."
        code, name = (exact or hits)[0]
        return (code, name), ""
    conn = sqlite3.connect(results_db())
    try:
        bill_watch.ensure(conn)
        if action == "refresh":
            res = bill_watch_run()
            feed = res.get("목록", {})
            return True, (f"법안 목록 최근 {feed.get('최근', '?')}건(새 {feed.get('새', '?')}) · 감시 법안 {res.get('법안', 0)}건 확인 · 새 연결 {res.get('새연결', 0)} · 본문 {res.get('본문', 0)} · 주가 {res.get('주가', 0)} · 알림 {res.get('알림 수', 0)}건")
        if action == "add_rule":
            name = one("name")
            laws = [x.strip() for x in one("laws").replace("，", ",").split(",") if x.strip()]
            kws = [x.strip() for x in one("kws").replace("，", ",").split(",") if x.strip()]
            raws = [x.strip() for x in one("stocks").replace("，", ",").split(",") if x.strip()]
            if not name or not raws or not (laws or kws):
                return False, "이름, 종목, 그리고 법 이름이나 본문 키워드 중 하나는 꼭 넣어 주세요."
            codes = []
            for raw in raws:
                st, why = pick_stock(conn, raw)
                if not st:
                    return False, why
                bill_watch.ensure_stock(conn, st[0], st[1])
                codes.append(st[0])
            bill_watch.add_rule(conn, name, laws, kws, codes)
            return True, f"감시 규칙을 추가했어요. 다음 수집 때 (또는 '지금 확인') 국회 법안을 받아 연결해요."
        if action == "del_rule":
            bill_watch.del_rule(conn, int(one("id") or 0))
            return True, "규칙을 지웠어요 (그 규칙이 자동으로 이은 연결도 함께 지웠어요)."
        if action == "link":
            key, raw = one("bill"), one("stock")
            if not key or not raw:
                return False, "종목 이름이나 코드를 넣어 주세요."
            st, why = pick_stock(conn, raw)
            if not st:
                return False, why
            nm, mk = bill_watch.ensure_stock(conn, st[0], st[1])
            bill_watch.link(conn, key, st[0], "수동")
            try:
                bill_watch.refresh_prices(conn, st[0])
            except Exception as e:
                return True, f"{nm}에 연결했어요 (주가는 아직 못 받았어요: {type(e).__name__})"
            return True, f"{nm}({mk or '시장 미확인'})에 연결했어요."
        if action == "unlink":
            bill_watch.unlink(conn, one("bill"), one("code"))
            return True, "연결을 풀었어요."
        if action == "fetch_text":
            key = one("bill")
            row = conn.execute("SELECT url FROM policy_items WHERE key=?", (key,)).fetchone()
            if not row or not row[0]:
                return False, "이 법안의 국회 주소가 없어요. 내용을 직접 붙여 넣어 주세요."
            try:
                txt = bill_watch.fetch_text(row[0])
            except Exception as e:
                return False, f"국회 페이지를 읽지 못했어요 ({type(e).__name__}). 내용을 직접 붙여 넣어 주세요."
            if not txt:
                return False, "페이지는 열렸는데 제안이유를 못 찾았어요. 내용을 직접 붙여 넣어 주세요."
            conn.execute("INSERT OR REPLACE INTO bill_text VALUES (?,?,?)", (key, dt.date.today().isoformat(), txt))
            conn.commit()
            return True, f"제안이유 {len(txt)}자를 가져왔어요."
        if action == "save_text":
            key, txt = one("bill"), (form.get("text") or "").strip()[:4000]
            if not key or not txt:
                return False, "붙여 넣을 내용을 넣어 주세요."
            conn.execute("INSERT OR REPLACE INTO bill_text VALUES (?,?,?)", (key, dt.date.today().isoformat(), txt))
            conn.commit()
            return True, "내용을 저장하고 다시 분석했어요."
        return False, "알 수 없는 동작이에요."
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        conn.close()


def lights_alerts(log=print):
    """하락 점검 신호등을 오늘 기록하고, 새로 켜진·꺼진 신호가 있으면 ntfy (첫 기록은 기준선이라 알림 없음)"""
    import drop_diag
    conn = sqlite3.connect(results_db())
    try:
        prev, now, ls = drop_diag.snapshot(conn)
    finally:
        conn.close()
    on, off = drop_diag.changes(prev, now, ls)
    n_on = sum(1 for st in now.values() if st == "on")
    log(f"하락 점검 신호등: 켜진 신호 {n_on}개 · 새로 켜짐 {len(on)} · 해제 {len(off)}")
    if (on or off) and env("DART_LIGHTS_NOTIFY", "1") != "0":
        url = env("DASHBOARD_URL")
        lines = ([f"▲ 켜짐: {', '.join(on)}"] if on else []) + ([f"▽ 해제: {', '.join(off)}"] if off else []) + [f"지금 켜진 신호 {n_on}개"]
        try:
            notify("하락 원인 신호 변화", "\n".join(lines), click=(url.rstrip("/") + "/diag") if url else "", tags=("traffic_light",))
        except Exception as e:
            log(f"신호등 알림 실패: {e}")
    return {"켜진 신호": n_on, "새로 켜짐": len(on), "해제": len(off)}


def cmd_run_reanalyze(args):
    """다시 분석만: 받아 둔 목록·원문으로 분석과 결과만 새로 만듦 (DART 호출 없음, 하루 한도와 무관)"""
    import glob
    from dart_engine import Engine, summarize, Stopped
    cfg = make_config()
    with RunLock():
        eng = Engine(cfg)
        started = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        stop = threading.Event()

        def beat():
            while not stop.wait(5):
                write_status(eng, "running")
        threading.Thread(target=beat, daemon=True).start()
        try:
            lists = sorted(glob.glob(os.path.join(cfg.cache, "reports_*.json")), key=os.path.getmtime)
            if not lists:
                raise RuntimeError("받아 둔 공시 목록이 없습니다. 먼저 보고서 수집을 한 번 끝까지 돌려 주세요.")
            with open(lists[-1], encoding="utf-8") as f:
                reports = json.load(f)
            eng._set_stage("1단계 목록 (저장된 것)")
            try:
                eng.add_stock_names(reports)
            except Exception:
                pass
            eng._set_stage("3단계 분석")
            detail = eng.analyze(reports)
            if cfg.add_prices:
                eng._set_stage("4단계 주가")
                eng.add_prices(detail)
            from dart_engine import drop_implausible
            drop_implausible(detail, getattr(eng, "prices", None) or {})
            eng._set_stage("엑셀 저장")
            eng.detail = detail
            path = eng.save_excel(detail, True)
            summary, _ = summarize(detail)
            info = dict(started=started, start=cfg.start, end=cfg.end, calls=0, complete=True,
                        rows=len(detail), excel=path or "", mode="다시 분석")
            save_results(detail, summary, info, getattr(eng, "prices", None), getattr(eng, "opens", None))
        except (Exception, Stopped) as e:
            stop.set()
            traceback.print_exc()
            write_status(eng, "failed", {"error": f"다시 분석 실패: {e}"})
            record_failure(started, f"다시 분석 실패: {e}")
            return 1
        stop.set()
        write_status(eng, "done", {"stage": "다시 분석 완료"})
        print(f"다시 분석 완료: 매매내역 {len(detail)}행 (DART 호출 0회)", flush=True)
        return 0


def cmd_run_market(args):
    """시장·정책만 받기"""
    from dart_engine import Engine
    cfg = make_config()
    with RunLock():
        os.makedirs(cfg.cache, exist_ok=True)
        eng = Engine(cfg)
        eng._set_stage("시장·정책")
        write_status(eng, "running")
        try:
            res = run_market_policy()
        except Exception as e:
            write_status(eng, "failed", {"error": f"시장·정책 수집 실패: {e}"})
            return 1
        write_status(eng, "done", {"stage": "시장·정책 완료"})
        print(f"시장·정책 완료: {res}", flush=True)
        return 0


def cmd_run_reports(args):
    """리포트만 수집: 한경컨센서스·네이버 리포트 + 리포트 종목 주가 (DART 공시는 건드리지 않음)"""
    from dart_engine import Engine
    import research
    cfg = make_config()
    with RunLock():
        os.makedirs(cfg.cache, exist_ok=True)
        eng = Engine(cfg)
        eng._set_stage("리포트 수집")
        stop = threading.Event()

        def beat():
            while not stop.wait(5):
                write_status(eng, "running")
        threading.Thread(target=beat, daemon=True).start()
        write_status(eng, "running")
        try:
            res = research.sync_all(results_db(), debug_dir=data_dir(), log=print,
                                    use_hk=env("HK_CONSENSUS", "1") != "0", use_nv=env("NAVER_RESEARCH", "1") != "0")
            record_reports(res)
            if env("DART_PRICES", "1") != "0":
                eng._set_stage("리포트 종목 주가")
                prices = add_report_prices(eng, {})
                conn = sqlite3.connect(results_db())
                with conn:
                    write_prices(conn, prices, eng.opens)
                conn.close()
        except Exception as e:
            stop.set()
            traceback.print_exc()
            write_status(eng, "failed", {"error": f"리포트 수집 실패: {e}"})
            return 1
        stop.set()
        write_status(eng, "done", {"stage": "리포트 수집 완료"})
        print(f"리포트 수집 완료: {res}", flush=True)
        return 0


def record_failure(started, message):
    try:
        conn = sqlite3.connect(results_db())
        conn.execute("CREATE TABLE IF NOT EXISTS runs (started TEXT, finished TEXT, ok INTEGER, info TEXT)")
        conn.execute("INSERT INTO runs VALUES (?, ?, 0, ?)",
                     (started, dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                      json.dumps({"error": message}, ensure_ascii=False)))
        conn.commit()
        conn.close()
    except Exception:
        pass


# ---------------- 매일 실행 ----------------
class RunLock:
    """수집이 두 개 동시에 돌지 않게 (타이머 + 폰의 '지금 수집')"""

    def __init__(self):
        self.path = data_dir() / "run.lock"
        self.f = None

    def __enter__(self):
        import fcntl
        self.f = open(self.path, "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise SystemExit("이미 수집이 진행 중입니다.")
        try:                                  # 잠금을 잡은 프로세스 번호를 적어 둠 (화면에서 멈춘 수집을 끝낼 때 씀)
            self.f.seek(0)
            self.f.truncate()
            self.f.write(str(os.getpid()))
            self.f.flush()
        except OSError:
            pass
        return self

    def __exit__(self, *a):
        self.f.close()


def is_running():
    import fcntl
    try:
        with open(data_dir() / "run.lock", "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


STUCK_SEC = 1500      # 진행 흔적이 25분 동안 그대로면 멈춘 것으로 봄


def _progress_sig():
    """지금 진행 상태의 지문: 처리 건수·단계·진행 흔적 시각·API 호출 수 중 하나라도 바뀌면 진행 중"""
    try:
        st = json.loads(status_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    try:
        prog = (data_dir() / "run_progress.txt").read_text().strip()
    except OSError:
        prog = ""
    return [st.get("done"), st.get("stage"), st.get("calls"), prog], st


def run_stuck(update=False):
    """수집 잠금은 잡혀 있는데 진행 지문이 25분 넘게 그대로면 멈춘 수집. (멈춤 여부, 문구)
    update=True(10분마다 도는 tick)일 때 지문과 바뀐 시각을 data/run_sig.json에 기록"""
    if not is_running():
        return False, ""
    sig, st = _progress_sig()
    f = data_dir() / "run_sig.json"
    try:
        old = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = None
    now = time.time()
    if not old or old.get("sig") != sig:
        if update or not old:
            try:
                f.write_text(json.dumps(dict(sig=sig, since=now)), encoding="utf-8")
            except OSError:
                pass
        return False, ""
    age = now - float(old.get("since") or now)
    if age > STUCK_SEC:
        return True, f"{st.get('stage', '')} 단계에서 {age / 60:.0f}분째 진행이 없어요"
    return False, ""


def write_status(eng, state, extra=None):
    s = eng.status() if eng else {}
    s.update(state=state, updated=time.time(), heartbeat=eng.heartbeat_line() if eng else "")
    if extra:
        s.update(extra)
    tmp = status_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, status_file())


def cmd_run(args):
    only = getattr(args, "only", None) or "all"
    if only == "reports":
        return cmd_run_reports(args)
    if only == "market":
        return cmd_run_market(args)
    if only == "reanalyze":
        return cmd_run_reanalyze(args)
    from dart_engine import Engine, DartError, Stopped, summarize, HEARTBEAT
    cfg = make_config()
    started = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    url = env("DASHBOARD_URL")
    with RunLock():
        eng = Engine(cfg)
        stop = threading.Event()

        def beat():   # 30초마다 생존 신호 + 대시보드용 진행 상황
            n = 0
            while not stop.wait(5):
                write_status(eng, "running")
                n += 5
                if n % HEARTBEAT == 0:
                    print(eng.heartbeat_line(), flush=True)
        threading.Thread(target=beat, daemon=True).start()
        write_status(eng, "running")
        print(f"DART 수집 시작 {started}  기간 {cfg.start}~{cfg.end}", flush=True)
        try:
            res = eng.run()
        except (DartError, Stopped) as e:
            stop.set()
            msg = str(e) or "중지됨"
            write_status(eng, "failed", {"error": msg})
            record_failure(started, msg)
            if not args.quiet:
                try:
                    notify("DART 수집 실패", msg, click=url, tags=("warning",))
                except Exception as ne:
                    print(f"알림 실패: {ne}", flush=True)
            return 1
        except Exception as e:
            stop.set()
            traceback.print_exc()
            msg = f"예상치 못한 오류: {type(e).__name__}: {e}"
            write_status(eng, "failed", {"error": msg})
            record_failure(started, msg)
            try:
                notify("DART 수집 실패", msg, click=url, tags=("warning",))
            except Exception:
                pass
            return 1
        stop.set()
        detail = getattr(eng, "detail", [])
        summary, _ = summarize(detail)
        info = dict(started=started, start=cfg.start, end=cfg.end, calls=res["calls"],
                    complete=res["complete"], rows=len(detail), excel=res["path"] or "")
        use_hk = only == "all" and env("HK_CONSENSUS", "1") != "0"
        use_nv = only == "all" and env("NAVER_RESEARCH", "1") != "0"
        if use_hk or use_nv:
            # 증권사 리포트·목표주가. 실패해도 DART 결과는 그대로 저장
            write_status(eng, "running", {"stage": "증권사 리포트"})
            try:
                import research
                info["reports"] = research.sync_all(results_db(), debug_dir=data_dir(), log=print,
                                                    use_hk=use_hk, use_nv=use_nv)
                record_reports(info["reports"])
            except Exception as e:
                info["reports"] = {"error": str(e)[:300]}
                print(f"리포트 수집 실패: {e}", flush=True)
        if only == "all":
            write_status(eng, "running", {"stage": "시장·정책"})
            info["market_policy"] = run_market_policy()
        prices = getattr(eng, "prices", None)
        if prices is not None and (use_hk or use_nv):
            write_status(eng, "running", {"stage": "리포트 종목 주가"})
            try:
                prices = add_report_prices(eng, prices)
            except Exception as e:
                print(f"리포트 종목 주가 실패: {e}", flush=True)
        new, first_run = save_results(detail, summary, info, prices, getattr(eng, "opens", None))
        write_status(eng, "done", {"new": len(new), "complete": res["complete"]})
        if first_run:
            print(f"첫 실행: 기준선 저장 (공시 {len({d['접수번호'] for d in detail})}건). 다음부터 새 공시를 알립니다.")
        elif new and not args.quiet and env("DART_NOTIFY", "1") != "0":
            by_rep = {}
            for d in detail:
                if d["접수번호"] in new:
                    by_rep.setdefault(d["접수번호"], []).append(d)
            by_rep = notify_filter(by_rep)
            lines = describe_new(by_rep)
            body = "\n".join(lines[:8]) + (f"\n…외 {len(lines) - 8}건" if len(lines) > 8 else "")
            try:
                if by_rep:
                    notify(f"새 단순투자 공시 {len(by_rep)}건", body,
                           click=(url.rstrip("/") + "/new") if url else "")
            except Exception as e:
                print(f"알림 실패: {e}", flush=True)
        print(f"완료: 매매내역 {len(detail)}행 · 새 공시 {len(new)}건 · API 호출 {res['calls']}회", flush=True)
        if not res["complete"]:
            print("※ 다 받지 못했습니다(호출 한도 등). 다음 실행 때 이어서 받습니다.")
        return 0


def last_run_started():
    try:
        conn = sqlite3.connect(results_db())
        row = conn.execute("SELECT MAX(started) FROM runs").fetchone()
        conn.close()
        return row[0] or ""
    except sqlite3.Error:
        return ""


def calendar_tick(now):
    """저녁 6시 이후 하루 한 번: 내일 ★ 일정이 있으면 알림"""
    if env("DART_CAL_NOTIFY", "1") == "0" or now.hour < 18:
        return
    state = data_dir() / "last_cal_notify.txt"
    today = now.date().isoformat()
    if (state.read_text().strip() if state.exists() else "") == today:
        return
    state.write_text(today)
    import market_calendar as mc
    tomorrow = now.date() + dt.timedelta(days=1)
    conn = sqlite3.connect(results_db())
    try:
        evs = [e for e in mc.events_between(tomorrow, tomorrow, conn) if e["important"]]
    finally:
        conn.close()
    if not evs:
        return
    url = env("DASHBOARD_URL")
    notify(f"내일 증시 일정 {len(evs)}건", "\n".join(f"· {e['title']}" + (f" — {e['note']}" if e['note'] else "") for e in evs),
           click=(url.rstrip("/") + "/calendar") if url else "", tags=("calendar",))


def news_collect(alert=True):
    """속보 제목을 받고 (alert이면) 속보·키워드 기사를 ntfy로 알림 → {기사, 새 기사, 검색 실패, 알림}"""
    import news
    res = news.sync(results_db())
    res["알림"] = 0
    if res.get("검색 실패") == len(news.FEEDS) or not alert or env("DART_NEWS_NOTIFY", "1") == "0":
        return res
    conn = sqlite3.connect(results_db())
    try:
        hits, total = news.pending_alerts(conn, env("DART_NEWS_KEYWORDS", ""))
    finally:
        conn.close()
    if hits:
        url = env("DASHBOARD_URL")
        lines = [f"[{h[2] or '뉴스'}] {h[1][:90]}" for h in hits] + ([f"…외 {total - len(hits)}건"] if total > len(hits) else [])
        notify(f"증시 속보 {total}건", "\n".join(lines), click=(url.rstrip("/") + "/news") if url else (hits[0][3] or ""), tags=("newspaper",))
        res["알림"] = total
    return res


def news_refresh_web():
    """속보 화면의 '지금 받기' 버튼: (성공 여부, 한 줄 결과)"""
    try:
        res = news_collect(alert=True)
    except Exception as e:
        return False, f"받는 중 오류: {type(e).__name__}: {str(e)[:100]}"
    if res.get("검색 실패") and res["검색 실패"] == len(__import__("news").FEEDS):
        return False, "검색이 전부 실패했어요 (설정 → 외부 데이터 연결 확인 → 속보 확인에서 이유를 볼 수 있어요)"
    return True, f"기사 {res['기사']}건 확인 · 새 기사 {res['새 기사']}건 · 검색 실패 {res['검색 실패']} · 알림 {res['알림']}건"


def news_tick(now):
    """10분마다 오는 tick에서, 설정한 간격(기본 20분)이 지났으면 해외 통신 속보 제목을 받고 속보·키워드 기사를 알림"""
    if env("DART_NEWS", "1") == "0":
        return
    try:
        every = max(10, int(env("DART_NEWS_MINUTES", "20") or 20))
    except ValueError:
        every = 20
    state = data_dir() / "last_news.txt"
    try:
        last = float(state.read_text().strip())
    except (OSError, ValueError):
        last = 0.0
    if now.timestamp() - last < every * 60 - 30:
        return
    state.write_text(str(now.timestamp()))
    res = news_collect(alert=True)
    import news
    if res.get("검색 실패") == len(news.FEEDS):
        print("뉴스 검색이 전부 실패했어요 (네트워크 확인)", flush=True)


def stuck_tick():
    """수집이 멈춘 것 같으면(잠금은 잡혀 있고 진행이 15분 넘게 없음) 한 번만 푸시하고, 진단용으로 상태를 파일에 남김"""
    stuck, why = run_stuck(update=True)
    if not stuck:
        return False
    try:
        st = json.loads(status_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    key = str(st.get("updated", ""))
    mark = data_dir() / "stuck_notified.txt"
    if mark.exists() and mark.read_text().strip() == key:
        return False
    mark.write_text(key)
    try:
        (data_dir() / "stuck_last.json").write_text(json.dumps(dict(found=dt.datetime.now().isoformat(timespec="seconds"), why=why, status=st), ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    url = env("DASHBOARD_URL")
    notify("수집이 멈춘 것 같아요", f"{why}\n서버에서 `sudo systemctl stop dart-daily` 로 정리하세요. 상태는 data/stuck_last.json에 남겼어요.",
           click=url.rstrip("/") if url else "", tags=("warning",))
    return True


def cmd_tick(args):
    """10분마다 타이머가 부름: 설정한 자동 수집 시각이 지났고 아직 안 돌았으면 수집."""
    now = dt.datetime.now()
    try:
        calendar_tick(now)
    except Exception as e:
        print(f"달력 알림 실패: {e}", flush=True)
    try:
        news_tick(now)
    except Exception as e:
        print(f"뉴스 속보 확인 실패: {e}", flush=True)
    try:
        stuck_tick()
    except Exception as e:
        print(f"멈춤 확인 실패: {e}", flush=True)
    try:
        auto_update_tick(now)
    except Exception as e:
        print(f"자동 업데이트 확인 실패: {e}", flush=True)
    if env("DART_WEEKDAYS_ONLY", "0") == "1" and now.weekday() >= 5:
        return 0
    due = [dt.datetime.combine(now.date(), t) for t in run_times() if dt.datetime.combine(now.date(), t) <= now]
    if not due:
        return 0
    slot = max(due).strftime("%Y-%m-%d %H:%M")
    state = data_dir() / "last_auto.txt"
    done = state.read_text().strip() if state.exists() else ""
    if not done and last_run_started() >= slot:
        done = slot          # 처음 바꾼 날: 이미 그 시각 이후에 돌았으면 다시 돌지 않음
        state.write_text(done)
    if done >= slot or is_running():
        return 0
    state.write_text(slot)   # 실패해도 10분마다 되풀이하지 않게 먼저 기록
    print(f"자동 수집 시각 {slot} → 수집 시작", flush=True)
    return cmd_run(argparse.Namespace(quiet=False, only="all"))


# ---------------- 백업 ----------------
BACKUP_RE = re.compile(r"^dart-backup-\d{8}-\d{6}\.tar\.gz$")


def backup_dir():
    return Path(env("DART_BACKUP_DIR", str(Path.home() / "backups"))).expanduser()


def backup_list():
    """[(파일 이름, 크기 MB, 만든 때)] 최신순"""
    d = backup_dir()
    out = []
    for p in sorted(d.glob("dart-backup-*.tar.gz"), reverse=True) if d.is_dir() else []:
        if BACKUP_RE.match(p.name):
            out.append((p.name, p.stat().st_size / 1048576, dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")))
    return out


def backup_busy():
    lock = backup_dir() / ".making"
    try:
        return lock.exists() and time.time() - lock.stat().st_mtime < 3600
    except OSError:
        return False


def backup_start():
    """백업을 백그라운드로 시작 (원문이 많으면 몇 분 걸림). (성공 여부, 문구)"""
    import subprocess
    if backup_busy():
        return False, "이미 백업을 만드는 중입니다. 잠시 뒤 새로고침하세요."
    script = ROOT / "scripts" / "backup_server.sh"
    if not script.exists():
        return False, "백업 스크립트가 없습니다. 설정 → 업데이트로 최신 버전을 받아 주세요."
    d = backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    lock = d / ".making"
    lock.write_text(dt.datetime.now().isoformat(), encoding="utf-8")
    cmd = f"'{script}' '{d}' 7 >> '{data_dir()}/backup.log' 2>&1; rm -f '{lock}'"
    subprocess.Popen(["/bin/bash", "-c", cmd], start_new_session=True, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, env={**os.environ, "DART_DATA_DIR": str(data_dir())})
    return True, "백업을 시작했습니다. 원문이 많으면 몇 분 걸려요. 잠시 뒤 새로고침하세요."


def backup_file(name, with_key):
    """다운로드용 백업 파일 바이트. with_key가 False면 설정 파일(API 키)을 뺌."""
    import io, tarfile
    if not BACKUP_RE.match(name or ""):
        return None
    p = backup_dir() / name
    if not p.is_file():
        return None
    if with_key:
        return p.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(p, "r:gz") as src, tarfile.open(fileobj=buf, mode="w:gz") as dst:
        for m in src.getmembers():
            if m.name.rstrip("/").endswith("env.txt"):
                continue
            f = src.extractfile(m) if m.isfile() else None
            dst.addfile(m, f)
    return buf.getvalue()


# ---------------- 프로그램 업데이트 ----------------
def _git(*args, timeout=60):
    import subprocess
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def update_log():
    return data_dir() / "update.log"


def update_running():
    import subprocess
    r = subprocess.run(["systemctl", "is-active", "--quiet", "dart-update"], capture_output=True)
    return r.returncode == 0


def update_info():
    """설정 화면용: 지금 버전, 마지막 확인 결과, 마지막 업데이트 기록"""
    _, cur = _git("log", "-1", "--format=%h · %cd", "--date=format:%Y-%m-%d %H:%M")
    try:
        check = json.loads((data_dir() / "update_check.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        check = {}
    try:
        log = update_log().read_text(encoding="utf-8").splitlines()[-12:]
    except OSError:
        log = []
    return dict(current=cur, check=check, log=log, running=update_running())


def check_update():
    """GitHub에 새 버전이 있는지 확인 → {'behind': n, 'items': [제목…]} 또는 {'error': …}"""
    code, out = _git("fetch", "-q", timeout=60)
    if code != 0:
        res = {"error": f"GitHub 확인 실패: {out[-200:]}"}
    else:
        _, n = _git("rev-list", "--count", "HEAD..@{u}")
        _, items = _git("log", "--format=%s", "HEAD..@{u}")
        res = {"behind": int(n or 0), "items": items.splitlines()[:10]}
    res["checked"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    (data_dir() / "update_check.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


JOB_FILES = [("world_status.json", "해외 증시 받기"), ("dispute_status.json", "지분분쟁 분석"), ("fin_status.json", "재무제표 분석"), ("fin_clue_status.json", "재무 단서 수집"),
             ("float_status.json", "전 종목 지분 스캔"), ("foreign_status.json", "외국인 지분 계산"), ("bigmoney_status.json", "큰 자금 흐름 받기"), ("themeflow_status.json", "테마 흐름 받기"), ("f13_status.json", "13F 받기"), ("legstudy_status.json", "입법 주가 분석"), ("legis_status.json", "입법 영향 기업 준비")]
QUEUE_MAX_SEC = 6 * 3600


def busy_jobs():
    """지금 돌고 있는 수집·분석 이름 목록 (멈춘 수집은 뺌). 업데이트는 이게 모두 끝난 뒤에 해야 서버가 다시 시작돼도 작업이 안 끊겨요"""
    import legis
    out = []
    stuck, _ = run_stuck()
    if is_running() and not stuck:
        out.append("수집")
    for f, label in JOB_FILES:
        st = legis.read_status(str(data_dir() / f))
        if st and st.get("running"):
            out.append(label)
    return out


def _is_ours(pid):
    """그 프로세스가 이 앱의 작업(dart_server.py)인지 확인 — 엉뚱한 프로세스를 끄지 않게"""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            return b"dart_server.py" in f.read()
    except (OSError, ValueError, TypeError):
        return False


def _children(pid):
    out = []
    try:
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    with open(f"/proc/{d}/stat", encoding="utf-8") as f:
                        ppid = int(f.read().rsplit(")", 1)[1].split()[1])
                except (OSError, ValueError, IndexError):
                    continue
                if ppid == pid:
                    out.append(int(d))
    except OSError:
        pass
    return out


def _kill_tree(pid):
    """프로세스와 그 자식들을 끝냄 (SIGTERM → 5초 뒤 남아 있으면 SIGKILL)"""
    import signal
    pids = [pid]
    for c in list(pids):
        pids += _children(c)
    for p_ in reversed(pids):
        try:
            os.kill(p_, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(25):
        time.sleep(0.2)
        if not any(os.path.exists(f"/proc/{p_}") for p_ in pids):
            return
    for p_ in pids:
        try:
            os.kill(p_, signal.SIGKILL)
        except OSError:
            pass


def job_details():
    """작업 현황 화면용: 돌고 있는 수집·분석의 [dict(key, name, pid, stage, progress, started, updated_age, same_for)]"""
    import legis
    out = []
    now = time.time()
    if is_running():
        try:
            st = json.loads(status_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        try:
            pid = int((data_dir() / "run.lock").read_text().strip() or 0)
        except (OSError, ValueError):
            pid = 0
        try:
            sig = json.loads((data_dir() / "run_sig.json").read_text(encoding="utf-8"))
            same = now - float(sig.get("since") or now)
        except (OSError, ValueError):
            same = None
        total, done = st.get("total") or 0, st.get("done") or 0
        out.append(dict(key="run", name="수집", pid=pid, stage=st.get("stage", ""), progress=(f"{done:,}/{total:,}" if total else ""), started="", updated_age=now - float(st.get("updated") or now), same_for=same))
    for f, label in JOB_FILES:
        st = legis.read_status(str(data_dir() / f))
        if st and st.get("running"):
            steps = st.get("steps") or []
            cur = next((x for x in steps if x.get("state") == "run"), steps[-1] if steps else {})
            out.append(dict(key=f, name=label, pid=st.get("pid") or 0, stage=cur.get("name", ""), progress=cur.get("msg", ""), started=st.get("started", ""), updated_age=None, same_for=None))
    return out


def stop_job(form):
    """멈춘 것 같은 수집·분석을 화면에서 끝냄. form: job = 'run' 또는 상태 파일 이름. (성공 여부, 안내)"""
    job = (form.get("job") or "").strip()
    if job == "run":
        try:
            pid = int((data_dir() / "run.lock").read_text().strip() or 0)
        except (OSError, ValueError):
            pid = 0
        if not pid or not _is_ours(pid):
            return False, "수집 프로세스를 찾지 못했어요. 서버에서 `sudo systemctl stop dart-daily`로 끝내 주세요."
        _kill_tree(pid)
        try:
            st = json.loads(status_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        st.update(state="failed", error="화면에서 중단했어요", updated=time.time())
        try:
            status_file().write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        return True, "수집을 중단했어요. 필요하면 다시 시작해 주세요."
    names = dict(JOB_FILES)
    if job not in names:
        return False, "알 수 없는 작업이에요."
    path = data_dir() / job
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "작업 상태를 읽지 못했어요."
    pid = st.get("pid")
    if pid and _is_ours(pid):
        _kill_tree(int(pid))
    st["running"] = False
    st["finished"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for x in st.get("steps") or []:
        if x.get("state") in ("run", "wait"):
            x.update(state="fail", msg="중단했어요")
    try:
        path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return True, f"{names[job]}을(를) 중단했어요."


def _queue_file():
    return data_dir() / "update_queue.json"


def update_queued():
    try:
        q = json.loads(_queue_file().read_text(encoding="utf-8"))
        return time.time() - float(q.get("since") or 0) < QUEUE_MAX_SEC
    except (OSError, ValueError):
        return False


def cancel_update_queue():
    try:
        _queue_file().unlink()
    except OSError:
        pass
    return True, "업데이트 예약을 취소했어요."


def start_update():
    """업데이트 시작. 수집·분석이 도는 중이면 거절하지 않고 끝나는 즉시 시작하도록 예약. (성공 여부, 문구)"""
    busy = busy_jobs()
    if busy:
        if update_queued():
            return True, f"이미 예약돼 있어요 — {', '.join(busy)} 끝나면 바로 업데이트해요."
        _queue_file().write_text(json.dumps(dict(since=time.time(), busy=busy), ensure_ascii=False), encoding="utf-8")
        return True, f"지금 {', '.join(busy)} 중이라 끝나면 바로 업데이트하도록 예약했어요. 화면은 그대로 두셔도 돼요 (취소는 업데이트 메뉴)."
    return _start_update_now()


def _update_tick():
    """예약된 업데이트 확인 한 번: 수집·분석이 모두 끝났으면 예약을 지우고 바로 시작. → 시작했으면 (성공 여부, 문구), 아니면 None"""
    if update_queued() and not busy_jobs():
        cancel_update_queue()
        ok, msg = _start_update_now()
        print(f"예약 업데이트: {'시작' if ok else '실패'} — {msg}", flush=True)
        try:
            with open(update_log(), "a", encoding="utf-8") as f:
                f.write(f"▶ {dt.datetime.now():%Y-%m-%d %H:%M} 예약 업데이트 {'시작' if ok else '실패: ' + msg}\n")
        except OSError:
            pass
        return ok, msg
    return None


def _update_watcher():
    """예약된 업데이트를 15초마다 확인 (대시보드 프로세스 안에서 돎)"""
    while True:
        time.sleep(15)
        try:
            _update_tick()
        except Exception as e:
            print(f"예약 업데이트 확인 실패: {e}", flush=True)


def _start_update_now():
    """업데이트를 별도 작업으로 시작 (대시보드가 재시작돼도 끊기지 않게). (성공 여부, 문구)"""
    import subprocess, pwd
    stuck, why = run_stuck()
    if update_running():
        return False, "이미 업데이트 중입니다."
    if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
        return False, "이 서버에서는 화면에서 업데이트할 권한이 없습니다. SSH로 scripts/update_server.sh를 실행하세요."
    user = pwd.getpwuid(os.getuid())
    log = update_log()
    cmd = ["sudo", "-n", "systemd-run", "--unit=dart-update", "--collect", f"--uid={user.pw_name}",
           f"--setenv=HOME={user.pw_dir}", f"--setenv=PATH={user.pw_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin",
           "/bin/bash", "-c", f"'{ROOT}/scripts/update_server.sh' >> '{log}' 2>&1"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return False, f"업데이트를 시작하지 못했습니다: {(r.stderr or r.stdout)[-200:]}"
    extra = (f" (수집이 멈춘 것으로 보여({why}) 그대로 진행했어요. 멈춘 수집은 자동으로 끊지 않으니 서버에서 "
             "`sudo systemctl stop dart-daily` 또는 `pkill -f \"dart_server.py run\"`로 정리해 주세요)") if stuck else ""
    return True, "업데이트를 시작했습니다. 1~3분 뒤 이 화면을 새로고침하세요. 중간에 화면이 잠깐 끊길 수 있습니다." + extra


def auto_update_tick(now):
    """설정에서 켜면 매일 05:07 이후 한 번 업데이트"""
    if env("DART_AUTO_UPDATE", "0") != "1" or now.time() < dt.time(5, 7):
        return
    state = data_dir() / "last_update_day.txt"
    today = now.date().isoformat()
    if (state.read_text().strip() if state.exists() else "") == today or is_running():
        return
    state.write_text(today)
    res = check_update()
    if res.get("behind"):
        ok, msg = start_update()
        print(f"자동 업데이트: {msg}", flush=True)


def cmd_update(args):
    import subprocess
    return subprocess.call(["bash", str(ROOT / "scripts" / "update_server.sh")])


# ---------------- 그 밖의 명령 ----------------
def cmd_net_check(args):
    import requests
    checks = [
        ("DART OpenAPI", f"https://opendart.fss.or.kr/api/list.json?crtfc_key={env('DART_API_KEY', 'x')}&page_count=1"),
        ("네이버 증권 시세", "https://fchart.stock.naver.com/sise.nhn?symbol=005930&timeframe=day&count=2&requestType=0"),
        ("ntfy 알림", env("NTFY_SERVER", "https://ntfy.sh")),
    ]
    bad = 0
    for name, url in checks:
        try:
            r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            note = ""
            if name.startswith("DART"):
                st = r.json().get("status")
                note = {"000": "정상", "013": "정상(조회 결과 없음)", "010": "API 키가 등록되지 않음",
                        "011": "사용할 수 없는 키", "020": "오늘 호출 한도 초과"}.get(st, f"상태 {st}")
                ok = st in ("000", "013")
            elif name.startswith("네이버"):
                ok = b"item data=" in r.content
                note = "정상" if ok else "시세 형식이 다름"
            else:
                ok = r.status_code < 500
                note = f"HTTP {r.status_code}"
        except Exception as e:
            ok, note = False, type(e).__name__
        bad += not ok
        print(f"  {'✔' if ok else '✖'} {name}: {note}")
    if bad:
        print("\n✖ 항목이 있습니다. 해외 서버라면 그 사이트가 해외 접속을 막는 것일 수 있습니다.")
    return 1 if bad else 0


def cmd_notify_test(args):
    if not env("NTFY_TOPIC"):
        print("NTFY_TOPIC이 비어 있습니다. .env에 부동산 앱과 같은 주제를 넣으세요.")
        return 1
    notify("DART 알림 시험", "이 알림이 보이면 설정 완료입니다.", click=env("DASHBOARD_URL"))
    print("보냈습니다. 폰의 ntfy 앱을 확인하세요.")
    return 0


def cmd_notify_test_web():
    """설정 화면의 '시험 알림' 버튼. (성공 여부, 문구)"""
    if not env("NTFY_TOPIC"):
        return False, "ntfy 주제가 비어 있습니다."
    try:
        notify("DART 알림 시험", "이 알림이 보이면 설정 완료입니다.", click=env("DASHBOARD_URL"))
        return True, "시험 알림을 보냈습니다. 폰의 ntfy 앱을 확인하세요."
    except Exception as e:
        return False, f"보내지 못했습니다: {e}"


def cmd_status(args):
    try:
        print(json.dumps(json.loads(status_file().read_text(encoding="utf-8")), ensure_ascii=False, indent=1))
    except OSError:
        print("아직 실행 기록이 없습니다.")
    return 0


def cmd_set_env(args):
    """.env 의 한 값을 바꿈. 값은 입력(stdin)으로 받음 (API 키가 명령줄에 남지 않게)."""
    value = sys.stdin.read().strip()
    if set_env_value(args.key, value, if_empty=args.if_empty):
        print(f"{args.key}를 저장했습니다.")
    else:
        print(f"{args.key}는 이미 있어서 그대로 둡니다.")
    return 0


def cmd_hk_check(args):
    """리포트(한경컨센서스·네이버 증권)를 한 번 받아 보고 결과를 보여 줌 (설치 후 확인용)"""
    import research
    res = research.sync_all(results_db(), debug_dir=data_dir(), log=print, first_days=args.days or None,
                            use_hk=args.source in ("all", "hk"), use_nv=args.source in ("all", "nv"))
    conn = sqlite3.connect(results_db())
    bad = 0
    for src, label in research.SOURCES.items():
        if src not in res:
            continue
        cnt = conn.execute("SELECT COUNT(*), COUNT(target), COUNT(DISTINCT code) FROM reports WHERE source=?",
                           (src,)).fetchone()
        if isinstance(res[src], str):
            bad += 1
            print(f"✖ {label}: {res[src]}")
        else:
            print(f"✔ {label}: 저장된 리포트 {cnt[0]}건 (목표가 있는 것 {cnt[1]}건, 종목 {cnt[2]}개), 이번에 새로 {res[src]}건")
    q = "SELECT source, date, name, code, broker, target, opinion FROM reports"
    rows = conn.execute(q + (" WHERE code=?" if args.code else "") + " ORDER BY date DESC LIMIT 10",
                        (args.code,) if args.code else ()).fetchall()
    for r in rows:
        print("  ", " | ".join(str(x) for x in r))
    if args.code:
        avg, n_b = research.consensus(conn, args.code)
        print(f"  → 증권사 {n_b}곳 목표가 평균 {avg:,.0f}원" if avg else "  → 최근 180일 목표가 없음")
    return 1 if bad else 0


def cmd_parse_check(args):
    """한 공시의 세부변동내역 표를 어떻게 읽었는지 보여 줌 (평균단가가 이상할 때 확인용)"""
    from bs4 import BeautifulSoup
    import dart_engine as de
    cache = make_config().cache
    xml = de.read_zip(de.zpath(cache, args.rcept_no))
    if not xml:
        print(f"원문이 없습니다: {de.zpath(cache, args.rcept_no)}")
        return 1
    soup = BeautifulSoup(xml, de.PARSER)
    for tb in soup.find_all("table"):
        head = tb.get_text(" ")
        if "변동일" not in head or "단가" not in head:
            continue
        desc, rows_ = de.explain_table(tb)
        print(f"[표] 인식한 칸: {desc}")
        for cells, res in rows_:
            print(" | ".join(cells)[:200])
            if res:
                _, _, qty, price, method, _, how = res
                print(f"   → 증감 {qty:,.0f} · 단가 {'-' if price is None else format(price, ',.0f')} · {method} [{how}]")
    return 0


def cmd_market_check(args):
    import stock_market
    keys = {k: bool(env_shared(k)) for k in ("ECOS_API_KEY", "DATA_GO_KR_KEY", "LAW_OC", "ASSEMBLY_API_KEY")}
    print("키:", ", ".join(f"{k} {'있음' if v else '없음'}" for k, v in keys.items()))
    res = run_market_policy()
    conn = sqlite3.connect(results_db())
    inds = stock_market.indicators(conn)
    for i in inds:
        sig = {1: "+1", 0: " 0", -1: "-1"}[i.signal]
        print(f"  [{sig}] {i.label}: {i.value_text} {i.change_text} — {i.reason or i.note}")
    name, score, n = stock_market.regime(inds)
    print(f"→ 시장 국면: {name} (점수 {score:+d}, 지표 {n}개)")
    try:
        rows = conn.execute("SELECT kind, date, title FROM policy_items WHERE key!='_meta' ORDER BY date DESC LIMIT 8").fetchall()
        for r in rows:
            print("  ", " | ".join(str(x) for x in r))
    except sqlite3.OperationalError:
        pass
    print(res.get("policy"))
    return 0


def krx_key_now():
    return read_env_file().get("KRX_API_KEY", "") or os.environ.get("KRX_API_KEY", "")


def save_krx_key(key, path=None):
    """KRX Open API 인증키를 .env 에 저장. (성공 여부, 안내 문구). 공백은 지우고, 영문·숫자·-_ 만 허용."""
    key = "".join((key or "").split())
    if not re.fullmatch(r"[A-Za-z0-9_\-]{16,100}", key):
        return False, "키 형식이 맞지 않아요. KRX Open API에서 받은 키를 그대로 붙여넣어 주세요 (공백 없이 영문·숫자 16~100자)."
    if path is None:
        set_env_value("KRX_API_KEY", key)
    else:
        set_env_value("KRX_API_KEY", key, path=path)
    return True, "KRX 키를 저장했어요."


def ext_check(src):
    """설정 → 연결 확인: 'krx' 또는 'lending'. 키와 서비스가 실제로 되는지, 받은 응답 모양 그대로 돌려줌."""
    if src == "krx":
        key = krx_key_now()
        if not key:
            return {"src": "krx", "error": "KRX 키가 아직 없어요. 설정에서 먼저 저장해 주세요."}
        import krx_api
        return {"src": "krx", "items": krx_api.check(key)}
    if src == "bonds":
        dk = read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", "")
        if not dk:
            return {"src": "bonds", "error": "DART 키가 아직 없어요. 설정에서 먼저 저장해 주세요."}
        import dart_bonds
        return {"src": "bonds", "items": dart_bonds.check(dk, str(data_dir() / "dart_cache"))}
    if src == "bills":
        import bill_watch
        conn = sqlite3.connect(results_db())
        try:
            return {"src": "bills", "items": bill_watch.check(env_shared("ASSEMBLY_API_KEY"), conn, law_oc=env_shared("LAW_OC"))}
        finally:
            conn.close()
    if src == "policy":
        import stock_policy

        def source(k):
            return "이 앱" if env(k) else "부동산 앱" if env_shared(k) else "없음"
        conn = sqlite3.connect(results_db())
        try:
            return {"src": "policy", "items": stock_policy.check(
                env_shared("DATA_GO_KR_KEY"), env_shared("LAW_OC"), env_shared("ASSEMBLY_API_KEY"),
                {k: source(k) for k in ("DATA_GO_KR_KEY", "LAW_OC", "ASSEMBLY_API_KEY")}, conn)}
        finally:
            conn.close()
    if src == "news":
        import news
        return {"src": "news", "items": news.check()}
    if src == "etf":
        import etf_share
        return {"src": "etf", "items": etf_share.check(krx_key_now())}
    if src == "ecos":
        import stock_market
        return {"src": "ecos", "items": stock_market.check_credit(env_shared("ECOS_API_KEY"))}
    key = env_shared("DATA_GO_KR_KEY")
    if not key:
        return {"src": "lending", "error": "공공데이터포털 키(DATA_GO_KR_KEY)가 없어요. 서버 .env나 부동산 앱 .env에 넣어 주세요."}
    import lending
    return {"src": "lending", "items": lending.check(key)}


def cmd_web(args):
    from dart_web import serve
    threading.Thread(target=_update_watcher, daemon=True).start()          # 예약된 업데이트를 수집·분석이 끝나는 대로 시작
    # 수집을 시작할 때 .env를 새로 읽도록, .env에서 온 값은 빼고 넘김
    child_env = {k: v for k, v in os.environ.items() if k not in DOTENV_KEYS}

    def save_key(key):
        ok, why = check_dart_key(key)
        if ok is False:
            return False, why
        set_env_value("DART_API_KEY", key)
        return True, why
    def settings_api():
        # 대시보드가 매 요청마다 .env를 새로 읽게 (설정 화면에서 바꾼 값이 바로 반영)
        os.environ.update({k: v for k, v in read_env_file().items() if k in DOTENV_KEYS or k not in os.environ})
        DOTENV_KEYS.update(read_env_file())
        return dict(spec=SETTINGS_SPEC, choices=CHOICES, values=current_settings(), apply=apply_settings,
                    next_run=next_auto_run(), links=parse_links(env("NAV_LINKS")),
                    realestate=env("REALESTATE_URL"), test_notify=cmd_notify_test_web,
                    update_info=update_info, check_update=check_update, start_update=start_update,
                    backup_list=backup_list, backup_busy=backup_busy, backup_start=backup_start,
                    backup_file=backup_file, krx_key=krx_key_now, save_krx_key=save_krx_key,
                    ext_check=ext_check, news_refresh=news_refresh_web, bills_action=bills_action, legis_prepare=legis_prepare, legis_action=legis_action, event_action=event_action, legstudy_run=legstudy_run, fin_run=fin_run, world_run=world_run, picks_snapshot=picks_snapshot, cancel_update_queue=cancel_update_queue, stop_job=stop_job, job_details=job_details, dispute_run=dispute_run, dispute_tag=dispute_tag, dispute_reset=dispute_reset, dispute_refresh=dispute_refresh, float_run=float_run, foreign_run=foreign_run, bigmoney_run=bigmoney_run, themeflow_run=themeflow_run, f13_run=f13_run, cot_run=cot_run, fin_clue_run=fin_clue_run, fin_action=fin_action, datagokr_key=lambda: env_shared("DATA_GO_KR_KEY"))
    serve(results_db(), host=args.host, port=args.port, child_env=child_env,
          get_key=lambda: read_env_file().get("DART_API_KEY", "") or os.environ.get("DART_API_KEY", ""),
          save_key=save_key, settings_api=settings_api)
    return 0


def main(argv=None):
    load_env()
    p = argparse.ArgumentParser(description="DART 단순투자 서버")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="수집·분석 한 번 실행")
    r.add_argument("--quiet", action="store_true", help="알림 보내지 않기")
    r.add_argument("--only", choices=["all", "dart", "reports", "market", "reanalyze"], default="all",
                   help="all: 전체, dart: DART 보고서만, reports: 증권사 리포트만, market: 시장·정책만")
    sub.add_parser("market-check", help="시장 지표·정책 소식을 받아 보고 결과 보기")
    pc = sub.add_parser("parse-check", help="한 공시의 표를 어떻게 읽었는지 보기")
    pc.add_argument("rcept_no", help="접수번호 (14자리)")
    w = sub.add_parser("web", help="대시보드")
    w.add_argument("--host", default=env("DART_WEB_HOST", "127.0.0.1"))
    w.add_argument("--port", type=int, default=int(env("DART_WEB_PORT", "8766")))
    sub.add_parser("tick", help="자동 수집 시각이면 수집 (타이머용)")
    sub.add_parser("legis-prepare", help="(내부용) 입법 영향 기업 준비 작업")
    sub.add_parser("legis-study", help="(내부용) 입법 주가 분석 작업")
    sub.add_parser("fin-analyze", help="(내부용) 재무제표 분석 작업")
    sub.add_parser("world-sync", help="(내부용) 해외 지수·종목 받기 작업")
    sub.add_parser("dispute-sync", help="(내부용) 지분분쟁 공시 훑기 작업")
    sub.add_parser("fin-clues", help="(내부용) 공시 단서 받기 작업")
    sub.add_parser("float-sync", help="(내부용) 품절주 유통주식 계산 작업")
    sub.add_parser("foreign-sync", help="(내부용) 시장 전체 외국인 지분 계산 작업")
    sub.add_parser("f13-sync", help="(내부용) SEC 13F 받기 작업")
    sub.add_parser("themeflow-sync", help="(내부용) 테마 흐름 받기 작업")
    sub.add_parser("bigmoney-sync", help="(내부용) 큰 자금 흐름(투자자별 순매수) 받기 작업")
    sub.add_parser("update", help="최신 코드 받아 설치")
    sub.add_parser("net-check")
    sub.add_parser("notify-test")
    sub.add_parser("status")
    for name in ("reports-check", "hk-check"):
        hk = sub.add_parser(name, help="증권사 리포트(한경컨센서스·네이버 증권) 받아 보기")
        hk.add_argument("code", nargs="?", default="", help="종목코드 (예: 005930)")
        hk.add_argument("--days", type=int, default=0, help="처음 받을 기간(일). 기본: 한경 180, 네이버 30")
        hk.add_argument("--source", choices=["all", "hk", "nv"], default="all")
    se = sub.add_parser("set-env", help=".env 값 바꾸기 (값은 입력으로)")
    se.add_argument("key")
    se.add_argument("--if-empty", action="store_true", help="비어 있을 때만")
    a = p.parse_args(argv)
    _enable_wal()
    return {"run": cmd_run, "web": cmd_web, "net-check": cmd_net_check, "notify-test": cmd_notify_test,
            "status": cmd_status, "set-env": cmd_set_env, "hk-check": cmd_hk_check, "reports-check": cmd_hk_check, "market-check": cmd_market_check, "parse-check": cmd_parse_check,
            "tick": cmd_tick, "update": cmd_update, "legis-prepare": cmd_legis_prepare, "legis-study": cmd_legis_study, "fin-analyze": cmd_fin_analyze, "world-sync": cmd_world_sync, "dispute-sync": cmd_dispute_sync, "float-sync": cmd_float_sync, "foreign-sync": cmd_foreign_sync, "bigmoney-sync": cmd_bigmoney_sync, "themeflow-sync": cmd_themeflow_sync, "f13-sync": cmd_f13_sync, "fin-clues": cmd_fin_clues}[a.cmd](a)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
