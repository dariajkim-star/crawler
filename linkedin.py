# LinkedIn 채용공고 크롤러
# 로그인 없이 접근 가능한 LinkedIn 공개(게스트) API를 사용함
# https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search
# 한 페이지 = 공고 25개 (start=0, 25, 50 ... 으로 페이징)
# 주의: 너무 빠르게 요청하면 429(요청 과다)가 뜸 -> time.sleep + 재시도로 예의있게 크롤링

from bs4 import BeautifulSoup
import requests
import pandas as pd
import threading
import time
import re
from html import unescape
from tqdm import tqdm

# saramin.py와 동일한 정제 함수 (문자열 버전)
def clean_text(text):
    if not text:
        return ""
    text = unescape(text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


BASE_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

# ── 요청 속도 ─────────────────────────────────────────
#
# 2026-12-11 22시 실행에서 429가 200회 떴고, 키워드 41개가 재시도를 소진해
# 중단됐다. 수집량이 1,746 → 951건으로 반토막 났는데 예외가 아니라 '빈손 성공'
# 이어서 아무 경고도 뜨지 않았다. 직후 단건 요청은 HTTP 200으로 결과를 돌려줬다.
# 즉 차단이 아니라 우리 요청 속도가 문제였다.
#
# 페이지 간격을 2초에서 늘리고, 키워드 사이에도 쉰다(예전에는 아예 없었다).
# 거기에 429를 보면 그 실행 내내 간격을 더 늘린다 — 처음부터 모든 요청을
# 느리게 하는 것보다, 조건을 보고 반응하는 쪽이 싸다.
PAGE_DELAY_SEC = 4.0       # 페이지 사이 기본 대기
KEYWORD_DELAY_SEC = 5.0    # 키워드 사이 대기
THROTTLE_STEP = 2.0        # 429를 볼 때마다 기본 대기에 더할 시간
THROTTLE_MAX = 20.0        # 더해진 대기의 상한

# 올라간 간격은 다시 내려와야 한다. 429가 한 번 몰리면 그 뒤로는 조건이 풀려도
# 실행이 끝날 때까지 가장 느린 간격을 유지하게 되기 때문이다.
# (2026-12-11 실측: 3개 키워드를 받는 사이 4초에서 22초까지 올라가 그대로 머물렀다)
THROTTLE_DECAY_AFTER = 10  # 연속 이만큼 성공하면 한 단계 되돌린다

# 429는 '천천히 해라'는 뜻이라 5초로는 짧다. 15 → 30 → 45 → 60초로 물러선다.
RETRY_WAIT_BASE = 15
RETRIES = 4

# 물러서는 시간을 늘린 만큼, 정말 막힌 날에 한 시간을 태우지 않도록 빠져나올
# 문이 필요하다. 연속으로 이만큼의 키워드가 '한 건도 못 받고' 재시도 소진으로
# 끝나면 이번 실행에서 LinkedIn을 포기한다. 포기한 사실은 run_all의 0건 키워드
# 감지에 그대로 잡혀 슬랙 알림에 나온다 — 조용히 사라지지 않는다.
#
# '한 건도 못 받고'가 핵심이다. 40건을 받고 5페이지에서 429를 만난 것은 막힌 게
# 아니라 깊이 들어가다 제한에 걸린 것이고, 사실 그게 평소 모습이다.
# (2026-12-11 23:03 실행: 첫 5개 키워드가 전부 중단으로 집계돼 포기했는데
#  그중 셋은 30·40·40건을 받아둔 상태였다. LinkedIn이 108건으로 주저앉았다.)
GIVE_UP_AFTER_CUT_SHORT = 8

_throttle_lock = threading.Lock()
_extra_delay = 0.0       # 429를 보며 늘어나는 추가 대기
_cut_short_streak = 0    # 연속으로 재시도가 소진된 키워드 수
_ok_streak = 0           # 429 없이 연달아 성공한 페이지 수
_given_up = False        # 이번 실행에서 LinkedIn을 포기했는지


def reset_run_state():
    """실행 시작마다 호출. 같은 프로세스에서 두 번 돌 수 있어서 필요하다
    (대시보드에서 수동 실행이 가능하다). run_all.main()이 불러 준다."""
    global _extra_delay, _cut_short_streak, _ok_streak, _given_up
    with _throttle_lock:
        _extra_delay = 0.0
        _cut_short_streak = 0
        _ok_streak = 0
        _given_up = False


def _note_throttled():
    """429를 봤다 — 이후 페이지 간격을 한 단계 늘린다."""
    global _extra_delay, _ok_streak
    with _throttle_lock:
        _ok_streak = 0
        if _extra_delay >= THROTTLE_MAX:
            return
        _extra_delay = min(_extra_delay + THROTTLE_STEP, THROTTLE_MAX)
        total = PAGE_DELAY_SEC + _extra_delay
    print(f"[LinkedIn] 속도 제한 감지 — 페이지 간격을 {total:.0f}초로 늘립니다",
          flush=True)


def _note_ok():
    """429 없이 한 페이지를 받았다 — 충분히 이어지면 간격을 되돌린다."""
    global _extra_delay, _ok_streak
    with _throttle_lock:
        _ok_streak += 1
        if _ok_streak < THROTTLE_DECAY_AFTER or _extra_delay <= 0:
            return
        _ok_streak = 0
        _extra_delay = max(_extra_delay - THROTTLE_STEP, 0.0)
        total = PAGE_DELAY_SEC + _extra_delay
    print(f"[LinkedIn] 연속 {THROTTLE_DECAY_AFTER}페이지 정상 — 페이지 간격을 "
          f"{total:.0f}초로 되돌립니다", flush=True)


def page_delay():
    with _throttle_lock:
        return PAGE_DELAY_SEC + _extra_delay


def fetch_page(keyword, start, location="South Korea", retries=None):
    """한 페이지(공고 25개)의 html을 받아옴. 429 뜨면 쉬었다가 재시도.
    반환: (html, 사유) — (None, "end")는 정상적인 결과 끝, (None, "error")는 오류로 포기."""
    if retries is None:
        retries = RETRIES
    params = {
        "keywords": keyword,
        "location": location,
        "start": start,
    }
    for attempt in range(retries):
        try:
            response = requests.get(BASE_URL, headers=HEADERS,
                                    params=params, timeout=10)
            # 200 정상 / 400 더 이상 페이지 없음 / 그 외(429 과다·403/999 봇차단·5xx)는 쉬었다 재시도
            if response.status_code == 200:
                _note_ok()
                return response.text, "ok"
            if response.status_code == 400:
                return None, "end"  # 결과 끝 (정상)
            wait = RETRY_WAIT_BASE * (attempt + 1)  # 점점 길게 쉬기
            if response.status_code == 429:
                _note_throttled()
                # 서버가 직접 알려주면 그 값을 따른다 (상한 2분)
                retry_after = response.headers.get("Retry-After", "").strip()
                if retry_after.isdigit():
                    wait = max(wait, min(int(retry_after), 120))
            print(f"[LinkedIn] '{keyword}' start={start} HTTP {response.status_code} — "
                  f"{wait}초 쉬고 재시도 {attempt + 1}/{retries}", flush=True)
            time.sleep(wait)
        except requests.RequestException as e:
            wait = RETRY_WAIT_BASE * (attempt + 1)
            print(f"[LinkedIn] '{keyword}' start={start} 요청 실패({e.__class__.__name__}) — "
                  f"{wait}초 쉬고 재시도 {attempt + 1}/{retries}", flush=True)
            time.sleep(wait)
    return None, "error"


def parse_jobs(html, keyword):
    """html에서 공고 카드(li)들을 뽑아서 dict 리스트로 반환"""
    soup = BeautifulSoup(html, "html.parser")
    rows = []

    for card in soup.select("li"):
        title = card.select_one("h3.base-search-card__title")
        company = card.select_one("h4.base-search-card__subtitle")
        location = card.select_one("span.job-search-card__location")
        link = card.select_one("a.base-card__full-link")
        posted = card.select_one("time")

        # 제목 없는 li는 공고 카드가 아님
        if not title:
            continue

        rows.append({
            "검색어": keyword,
            "공고 이름": clean_text(title.get_text()),
            "회사 이름": clean_text(company.get_text() if company else ""),
            "회사 위치": clean_text(location.get_text() if location else ""),
            "게시일": posted.get("datetime", "") if posted else "",
            "링크": link.get("href", "").split("?")[0] if link else "",
        })
    return rows


def crawling_data(keyword, max_pages=10, location="South Korea"):
    """키워드 하나를 max_pages 페이지까지 크롤링"""
    global _cut_short_streak, _given_up

    with _throttle_lock:
        if _given_up:
            return []  # 이번 실행에서는 LinkedIn을 포기했다

    all_rows = []
    cut_short = False
    for page in tqdm(range(max_pages), desc=f"'{keyword}' 크롤링중"):
        html, why = fetch_page(keyword, start=page * 25, location=location)
        if not html:
            if why == "error":
                # 오류로 포기한 경우는 '결과 끝'과 다르므로 흔적을 남김
                cut_short = True
                print(f"[LinkedIn] '{keyword}' {page + 1}페이지에서 오류로 중단 "
                      f"(수집분 {len(all_rows)}건은 유지)", flush=True)
            break  # end면 더 이상 결과 없음 (정상 종료)

        rows = parse_jobs(html, keyword)
        if not rows:
            break

        all_rows.extend(rows)
        time.sleep(page_delay())  # 예의는 국룰

    # 빈손 중단이 연달아 이어지면 사이트가 우리를 막은 것으로 보고 손을 뗀다.
    # 한 건이라도 받아낸 키워드가 나오면 연속 기록은 초기화된다.
    blanked = cut_short and not all_rows
    with _throttle_lock:
        _cut_short_streak = _cut_short_streak + 1 if blanked else 0
        give_up = _cut_short_streak >= GIVE_UP_AFTER_CUT_SHORT
        if give_up:
            _given_up = True
            streak = _cut_short_streak
    if give_up:
        print(f"[LinkedIn] 연속 {streak}개 키워드가 재시도 소진 — "
              f"이번 실행에서는 LinkedIn 수집을 포기합니다", flush=True)
        return all_rows

    time.sleep(KEYWORD_DELAY_SEC)
    return all_rows


if __name__ == "__main__":
    # 키워드는 config.py에서 직군별로 관리
    from config import ALL_KEYWORDS, MAX_PAGES

    corpus = []
    for kw in ALL_KEYWORDS:
        corpus.extend(crawling_data(kw, max_pages=MAX_PAGES))

    df = pd.DataFrame(corpus)
    # 같은 공고가 여러 키워드에 걸리면 중복 -> 링크 기준으로 제거
    df = df.drop_duplicates(subset=["링크"]).reset_index(drop=True)
    print(df.head())
    print(f"총 {len(df)}건 수집됨")

    df.to_csv("./linkedin_result.csv", index=False, encoding="utf-8-sig")
    # 웹 대시보드(job_board.html)에서 읽을 수 있게 json으로도 저장
    df.to_json("./linkedin_result.json", orient="records", force_ascii=False, indent=2)
