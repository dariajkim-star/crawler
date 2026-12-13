# 사람인 + 고용24 + LinkedIn + WWR + 피플앤잡 크롤러를 전부 실행하고
# 1) 소스별 csv/json 저장
# 2) all_jobs.csv / all_jobs.json 으로 통합 저장 (대시보드 job_board.html이 읽는 파일)
#
# 효율화: 소스 3개를 스레드로 "동시에" 크롤링 (사이트별 요청 간격 2초는 그대로 유지)
# 키워드/직군은 config.py에서 관리

import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pandas as pd

import saramin
import work24
import linkedin
import weworkremotely
import peoplenjob
from config import ALL_KEYWORDS, KEYWORD_TO_CATEGORY, MAX_PAGES
from scoring import is_noise, normalize_deadline, score_job

BASE_DIR = Path(__file__).parent
BACKUP_DIR = BASE_DIR / "backups"

# 부분 실패 방어: 직전 결과의 이 비율 미만으로 줄면 덮어쓰지 않는다.
# 소스 하나만 살아남아도 통합 파일이 그 크기로 교체되던 문제를 막는다.
SHRINK_GUARD_RATIO = 0.5
BACKUP_KEEP = 7  # 통합 파일 백업 보관 개수

# ── 실행 시간 예산 (절전 동결 방어) ───────────────────
#
# PC가 절전·최대절전에 들어가면 이 프로세스는 그 자리에서 얼어붙고, 깨어나면
# 아무 일도 없던 것처럼 남은 수집을 이어서 마치고 저장한다. 그 결과물은
# 동결 전에 받은 공고와 깨어난 뒤에 받은 공고가 섞인 물건이고, '오늘마감'처럼
# 상대적인 마감일은 동결된 날짜 기준으로 계산돼 전부 어긋난다.
#
# 2026-12-02 10:30에 시작한 실행이 12-09 10:07에 "완료 — 10,123건"으로 저장됐다.
# 그 기록 때문에 그날 10:30 정기 실행과 17:30 재시도까지 '오늘 이미 완주함'으로
# 건너뛰었다. 12-03~12-09, 이레 동안 수집이 한 번도 갱신되지 않았다.
# 11-22 10:32 → 11-24 09:47(이틀)도 같은 사고다.
#
# 정상 실행은 관측된 가장 긴 것이 2시간 58분이었다(키워드 51개). 예산을 넘기면
# 모은 것을 버리고 비켜서, 다음 예약 시각이 처음부터 새로 수집하게 한다.
# 낡은 결과를 남기는 것보다 그날 한 번 빠지는 게 싸다.
MAX_RUN_HOURS = float(os.environ.get("MAX_RUN_HOURS", "6"))

# 체크포인트 사이가 이만큼 비면 그 사이 PC가 잠든 것으로 본다. 키워드 하나는
# 아무리 느려도 몇 분이라, 15분 공백은 수집이 느린 것으로 설명되지 않는다.
FREEZE_GAP_SEC = 15 * 60

# ── 소스가 조용히 쪼그라드는 것을 잡는 두 지표 ─────────
#
# 2026-12-11 22시 실행에서 LinkedIn이 1,746 → 951건으로 반토막 났는데 키워드
# 실패는 0건으로 집계됐다. 원인은 LinkedIn의 속도 제한이었다(로그에 HTTP 429가
# 200회, '오류로 중단'이 41회). fetch_page가 재시도를 소진하면 crawling_data는
# 그때까지 모은 것만 들고 정상 종료한다 — 예외가 아니라 '빈손 성공'이라서
# failed 카운트에 잡히지 않고 아무 경고도 뜨지 않았다.
#
# 기존 관문으로는 안 걸린다. dead_sources는 소스 전체가 0건일 때만 걸리고,
# 전체 급감 가드(0.5)는 이번 경우가 직전의 89%여서 통과했다. 0.7로 올려도 못 잡는다.
# 그래서 '소스별'로, 그리고 '키워드별'로 따로 본다.
# 0건 키워드는 비율만으로 보면 오경보가 난다. WWR은 영문 원격 구인 사이트라
# 한글 키워드 대부분이 원래 0건이고(2026-12-11 실행에서 34/46개), 고용24도
# 12/46개가 0건이었다. 둘 다 수집량은 직전과 똑같이 317건·599건이었다.
# 그래서 '0건 키워드가 많다'와 '수집량도 줄었다'가 함께일 때만 경고한다.
EMPTY_KEYWORD_WARN_RATIO = 0.15  # 키워드의 이 비율 이상이 0건이고,
SPARSE_NEEDS_DROP_RATIO = 0.15   # 수집량도 이만큼 줄었을 때 경고
SOURCE_DROP_WARN_RATIO = 0.35    # 수집량만으로도 이만큼 줄면 단독으로 경고
SOURCE_DROP_MIN_PREV = 100       # 직전이 이보다 적은 소스는 변동폭이 커서 제외

_clock_lock = threading.Lock()
_run_started = None   # 수집 시작 시각
_last_tick = None     # 마지막 체크포인트 시각
_frozen_sec = 0.0     # 공백으로 날아간 시간 합계


class RunExpired(RuntimeError):
    """실행이 시간 예산을 넘겼다 — 모은 것을 저장하지 않고 버린다."""


def start_clock():
    """수집 시작 시점을 기록한다. main() 맨 앞에서 한 번 부른다."""
    global _run_started, _last_tick, _frozen_sec
    with _clock_lock:
        _run_started = _last_tick = time.time()
        _frozen_sec = 0.0


def checkpoint(label):
    """수집 중간중간 부른다. 예산을 넘겼으면 RunExpired를 던진다.

    동결 여부는 '직전 체크포인트와의 간격'으로 알아본다. 다만 간격만으로는
    중단하지 않는다 — 30분 졸다 깬 것은 결과를 버릴 이유가 못 되고, 간격은
    왜 예산을 넘겼는지 로그에 설명을 남기는 용도다. 버리는 기준은 총 경과다.

    소스 5개가 각자 스레드에서 부르므로 갱신은 잠금 안에서 한다.
    """
    global _last_tick, _frozen_sec
    if _run_started is None:   # start_clock() 없이 쓰면 아무 일도 하지 않는다
        return
    now = time.time()
    with _clock_lock:
        gap = now - _last_tick
        _last_tick = now
        if gap > FREEZE_GAP_SEC:
            _frozen_sec += gap
            print(f"[시계] {label} 직전 {gap / 60:.0f}분 공백 — PC 절전 추정 "
                  f"(누적 {_frozen_sec / 60:.0f}분)", flush=True)
        elapsed = now - _run_started
        frozen = _frozen_sec

    if elapsed > MAX_RUN_HOURS * 3600:
        raise RunExpired(
            f"수집 시작 후 {elapsed / 3600:.1f}시간이 지났습니다 "
            f"(예산 {MAX_RUN_HOURS:g}시간, 그중 절전 추정 {frozen / 3600:.1f}시간). "
            f"지금 저장하면 오래된 수집분과 방금 수집분이 섞이므로 버립니다. "
            f"다음 예약 시각에 처음부터 새로 수집합니다."
        )

# 절전 방어: 크롤링 중에는 Windows가 PC를 재우지 못하게 막는다.
#
# 작업 스케줄러는 WakeToRun으로 10:30에 PC를 깨워 주지만, 작업의 동작(VBS)은
# python을 띄우고 1초 만에 끝난다. 그러면 "아직 할 일이 있다"고 Windows에
# 알려 주는 주체가 아무도 없어서, 타이머로 깨어난 PC는 곧 다시 잠들고
# 고아가 된 python만 동결된다. 전원 계획이 '절전 안 함'이어도 이렇게 된다.
# 2026-11-22(이틀), 12-02(이레), 12-12(418분) 세 번 모두 이 모양이었다.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_awake_lock = threading.Lock()
_awake_depth = 0


def keep_awake():
    """자동 절전을 막는다. allow_sleep()과 짝으로 쓴다. 성공하면 True.

    화면은 건드리지 않는다(ES_DISPLAY_REQUIRED를 쓰지 않음) — 모니터는 평소대로 꺼진다.
    사용자가 직접 재우거나 덮개를 닫는 것은 막지 못하는데, 그건 의도된 절전이고
    그 경우에도 checkpoint()의 벽시계가 깨어난 뒤 낡은 결과를 버려 준다.

    요청은 부른 스레드에 묶이므로 acquire/release를 같은 스레드에서 해야 한다.
    main()이 양쪽을 다 부르니 그 조건은 지켜진다.
    """
    global _awake_depth
    with _awake_lock:
        _awake_depth += 1
        if _awake_depth > 1:
            return True            # 이미 걸려 있다
        try:
            import ctypes

            ok = ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception as e:
            _awake_depth -= 1
            print(f"절전 차단 실패 — 그대로 진행합니다 ({type(e).__name__}: {e})",
                  flush=True)
            return False
        if not ok:
            _awake_depth -= 1
            print("절전 차단 실패 — 그대로 진행합니다 "
                  "(SetThreadExecutionState가 0을 반환)", flush=True)
            return False
        print("절전 차단 ON — 크롤링이 끝날 때까지 PC를 깨워 둡니다", flush=True)
        return True


def allow_sleep():
    """절전 차단을 돌려준다. 안 불러도 프로세스가 끝나면 OS가 알아서 해제한다.

    대시보드에서 수동 실행할 때는 서버 프로세스가 계속 살아 있으므로,
    여기서 돌려주지 않으면 그 PC는 영원히 잠들지 못한다.
    """
    global _awake_depth
    with _awake_lock:
        if _awake_depth == 0:
            return
        _awake_depth -= 1
        if _awake_depth:
            return
        try:
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except Exception:
            pass
        print("절전 차단 OFF", flush=True)


# 통합 파일에 들어갈 공통 컬럼
COMMON_COLS = ["출처", "직군", "검색어", "공고 이름", "회사 이름", "회사 위치",
               "게시일", "마감일", "링크", "점수", "워치리스트"]

SOURCES = [
    ("사람인", saramin, "saramin_result"),
    ("고용24", work24, "work24_result"),
    ("LinkedIn", linkedin, "linkedin_result"),
    ("WWR", weworkremotely, "weworkremotely_result"),
    ("피플앤잡", peoplenjob, "peoplenjob_result"),
]


def previous_row_count():
    """직전 all_jobs.csv의 행수 (헤더 제외). 없으면 0."""
    p = BASE_DIR / "all_jobs.csv"
    if not p.exists():
        return 0
    try:
        with open(p, encoding="utf-8-sig") as f:
            return max(sum(1 for _ in f) - 1, 0)
    except OSError:
        return 0


def previous_source_counts():
    """직전 all_jobs.csv의 출처별 건수. 없거나 못 읽으면 빈 dict.

    저장으로 덮어쓰기 전에 불러야 한다. 비교 대상이 '통합·필터를 거친 최종
    결과'이므로, 현재 쪽도 merged에서 세어야 같은 기준이 된다.
    """
    p = BASE_DIR / "all_jobs.csv"
    if not p.exists():
        return {}
    try:
        prev = pd.read_csv(p, usecols=["출처"])
    except Exception as e:
        print(f"직전 출처별 건수를 읽지 못했습니다 ({type(e).__name__}) — 급감 비교 생략",
              flush=True)
        return {}
    return {str(k): int(v) for k, v in prev["출처"].value_counts().items()}


def backup_previous():
    """직전 통합 파일을 사본으로 남기고 오래된 백업을 정리.

    부분 실패한 결과가 멀쩡한 파일을 덮어쓴 경우 되돌릴 수 있게 한다.
    """
    src = BASE_DIR / "all_jobs.csv"
    if not src.exists():
        return
    try:
        BACKUP_DIR.mkdir(exist_ok=True)
        stamp = datetime.fromtimestamp(src.stat().st_mtime).strftime("%Y%m%d_%H%M%S")
        shutil.copy2(src, BACKUP_DIR / f"all_jobs_{stamp}.csv")
        for old in sorted(BACKUP_DIR.glob("all_jobs_*.csv"))[:-BACKUP_KEEP]:
            old.unlink()
    except OSError as e:
        print(f"백업 실패 → 계속 진행 ({type(e).__name__}: {e})", flush=True)


def dedup_by_link(df, label):
    """링크 없는 행을 세어서 버린 뒤, 링크 기준으로 중복 제거.

    drop_duplicates(subset=["링크"])만 쓰면 빈 링크끼리 서로 중복으로 취급돼
    첫 행만 남고 나머지가 로그 한 줄 없이 사라진다. 링크가 없는 공고는 열 수도
    없고 history.ingest도 건너뛰므로, 몇 건을 왜 버렸는지 남기고 먼저 제외한다.
    """
    if df.empty or "링크" not in df.columns:
        return df
    link = df["링크"].fillna("").astype(str).str.strip()
    missing = int((link == "").sum())
    if missing:
        print(f"[{label}] 링크 없는 공고 {missing}건 제외 (파싱 실패 추정)", flush=True)
    df = df[link != ""]
    return df.drop_duplicates(subset=["링크"]).reset_index(drop=True)


def safe_score(row):
    """한 행의 스코어링 실패가 그날 크롤링 전체를 날리지 않도록 감싼다."""
    try:
        return score_job(row)
    except Exception as e:
        print(f"스코어링 실패 → 0점 처리 ({type(e).__name__}: {e})", flush=True)
        return 0, False, []


def run_source(name, module, filename):
    """크롤러 모듈 하나를 전체 키워드로 실행하고 소스별 파일 저장.

    반환: (DataFrame, 통계 dict)
      failed    예외로 실패한 키워드 수
      empty     예외는 없었지만 한 건도 못 받은 키워드 수 (속도제한의 흔적)
      attempted 시도한 키워드 수
    """
    rows = []
    failed = 0
    empty = 0
    attempted = 0

    if not getattr(module, "SUPPORTS_KEYWORD_SEARCH", True):
        # 사이트가 키워드 검색을 지원하지 않는 경우(피플앤잡): 키워드마다 돌면 같은
        # 목록을 41번 받아 낭비되고, 첫 키워드가 전체를 선점해 직군이 오분류된다.
        # 목록을 한 번만 받고 직군은 크롤러가 제목 매칭으로 채운다.
        attempted = 1
        try:
            checkpoint(f"{name} 목록 수집")
            rows = module.crawling_data(max_pages=MAX_PAGES)
            checkpoint(f"{name} 목록 수집 직후")
            if not rows:
                empty = 1
            print(f"[{name}] 목록 1회 수집 완료 (키워드 검색 미지원 사이트)", flush=True)
        except Exception as e:
            failed = len(ALL_KEYWORDS)
            empty = 1
            print(f"[{name}] 목록 수집 실패 ({type(e).__name__}: {e})", flush=True)
    else:
        for i, kw in enumerate(ALL_KEYWORDS, 1):
            attempted += 1
            # 사이트가 일시적으로 응답하지 않아도(타임아웃 등) 키워드 하나만 건너뛰고 계속 진행
            try:
                # 키워드마다 시계를 본다. 동결된 채 깨어나면 여기서 걸러진다.
                checkpoint(f"{name} '{kw}'")
                before = len(rows)
                rows.extend(module.crawling_data(kw, max_pages=MAX_PAGES))
                got = len(rows) - before
                # 예외 없이 0건으로 끝난 키워드. 속도 제한에 걸리면 이 모양이 된다.
                if got == 0:
                    empty += 1
                # 병렬 실행 시 tqdm 진행바가 섞여 보이므로, 읽기 쉬운 완료 로그를 따로 남김
                print(f"[{name}] '{kw}' 완료 ({i}/{len(ALL_KEYWORDS)}) {got}건", flush=True)
            except Exception as e:
                failed += 1
                print(f"[{name}] '{kw}' 실패 → 건너뜀 ({type(e).__name__}: {e})", flush=True)
        if failed:
            print(f"[{name}] 키워드 {failed}/{len(ALL_KEYWORDS)}개 실패", flush=True)
        if empty:
            print(f"[{name}] 키워드 {empty}/{attempted}개가 0건 — 속도제한·차단 의심",
                  flush=True)

    stats = {"failed": failed, "empty": empty, "attempted": attempted}

    df = pd.DataFrame(rows)
    if df.empty:
        print(f"[{name}] 수집된 공고 없음", flush=True)
        return df, stats

    df = dedup_by_link(df, name)
    if df.empty:
        print(f"[{name}] 링크 있는 공고 없음", flush=True)
        return df, stats
    df["직군"] = df["검색어"].map(KEYWORD_TO_CATEGORY).fillna("기타")
    df["출처"] = name  # 소스별 파일에도 출처가 들어가도록 저장 전에 붙인다
    print(f"[{name}] {len(df)}건 수집", flush=True)

    df.to_csv(BASE_DIR / f"{filename}.csv", index=False, encoding="utf-8-sig")
    df.to_json(BASE_DIR / f"{filename}.json", orient="records", force_ascii=False, indent=2)

    return df, stats


def main(force_write=None):
    """크롤링 한 번. 절전 차단을 걸고 _run()에 넘긴다.

    래퍼로 분리한 이유: _run()에는 중간에 빠져나가는 경로가 여러 개(RunExpired,
    급감 가드, 예상 못 한 예외) 있어서, 어느 쪽으로 끝나도 절전 차단이 반드시
    풀리게 하려면 try/finally가 필요하다.
    """
    keep_awake()
    try:
        return _run(force_write=force_write)
    finally:
        allow_sleep()


def _run(force_write=None):
    """전체 크롤링 후 통합 파일 저장. 반환한 DataFrame의 .attrs에 실패 요약이 담긴다.

    force_write: 급감 가드를 무시하고 덮어쓸지. None이면 환경변수 FORCE_WRITE로 결정.
    """
    if force_write is None:
        force_write = os.environ.get("FORCE_WRITE", "").strip() not in ("", "0")

    start_clock()

    # 크롤러가 실행 중에 쌓는 상태(LinkedIn의 속도 제한 누적 등)를 초기화한다.
    # 같은 프로세스에서 두 번 돌 수 있다 — 대시보드에서 수동 실행이 가능하다.
    for _, module, _ in SOURCES:
        reset = getattr(module, "reset_run_state", None)
        if callable(reset):
            reset()

    # 소스들을 병렬로 (같은 사이트에 동시 요청하는 게 아니므로 각 사이트 부담은 동일)
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        futures = {pool.submit(run_source, name, module, filename): name
                   for name, module, filename in SOURCES}
        frames, failures, counts, sparse_stats = [], {}, {}, {}
        for f, name in futures.items():
            # 소스 하나가 통째로 죽어도 나머지 소스가 모은 결과는 살린다
            try:
                df, st = f.result()
                failures[name] = st["failed"]
                sparse_stats[name] = (st["empty"], st["attempted"])
                counts[name] = len(df)
                frames.append(df)
            except RunExpired:
                # 시간 예산 초과는 소스 하나의 실패가 아니라 실행 전체의 중단이다.
                # 남은 스레드들도 각자 다음 체크포인트에서 같이 빠져나온다.
                raise
            except Exception as e:
                failures[name] = len(ALL_KEYWORDS)  # 통째로 실패 = 전 키워드 실패
                sparse_stats[name] = (len(ALL_KEYWORDS), len(ALL_KEYWORDS))
                counts[name] = 0
                print(f"[{name}] 소스 전체 실패 → 제외 ({type(e).__name__}: {e})", flush=True)

    # 0건인 소스는 예외 없이도 나올 수 있다(차단 페이지를 200 OK로 받으면 목록이 비어
    # 조용히 종료됨). 실패 카운트가 아니라 실제 수집 건수로 판정해야 잡힌다.
    dead = [n for n, _, _ in SOURCES if counts.get(n, 0) == 0]
    if dead:
        print(f"경고: 소스 {', '.join(dead)} 가 한 건도 수집하지 못했습니다", flush=True)

    frames = [df for df in frames if not df.empty]
    if not frames:
        raise RuntimeError("모든 소스 크롤링 실패 — all_jobs 파일을 갱신하지 않음")

    merged = pd.concat(frames, ignore_index=True)

    # 소스 간 중복·빈 링크도 한 번 더 정리 (같은 공고가 두 사이트에 올라오는 경우)
    merged = dedup_by_link(merged, "통합")

    # 노이즈 필터: 제목에 제외 키워드(보험영업 등)가 있으면 버림
    before = len(merged)
    merged = merged[~merged["공고 이름"].map(is_noise)].reset_index(drop=True)
    print(f"노이즈 필터: {before - len(merged)}건 제외", flush=True)

    # 마감일 포맷 통일: 소스마다 '~ 09/30(수)' · '2026-09-30' · '오늘마감' · 센티넬이
    # 섞여 있어 대시보드에서 정렬·필터가 불가능했다. ISO 또는 '상시채용'으로 맞춘다.
    if "마감일" in merged.columns:
        merged["마감일"] = merged["마감일"].map(normalize_deadline)

    # 스코어링 (신규 가점은 이력DB를 아는 run_and_notify에서 반영)
    scored = merged.apply(safe_score, axis=1)
    merged["점수"] = [s[0] for s in scored]
    merged["워치리스트"] = [s[1] for s in scored]

    # 소스마다 컬럼이 조금씩 달라서 공통 컬럼으로 정리 (없는 컬럼은 빈칸)
    for col in COMMON_COLS:
        if col not in merged.columns:
            merged[col] = ""
    merged = merged[COMMON_COLS].fillna("")

    print(merged["출처"].value_counts(), flush=True)

    # 소스별 급감 감지. 전체 급감 가드는 한 소스가 반토막 나도 총량이 크게
    # 안 줄면 통과하므로, 소스마다 직전 실행과 견준다. 저장을 막지는 않는다 —
    # 한 소스가 주저앉았다고 나머지 넷이 새로 모은 것을 버릴 이유는 없다.
    prev_src = previous_source_counts()
    cur_src = {str(k): int(v) for k, v in merged["출처"].value_counts().items()}
    shrunk = {}
    for n in prev_src:
        p, c = prev_src[n], cur_src.get(n, 0)
        if p >= SOURCE_DROP_MIN_PREV and c < p * (1 - SOURCE_DROP_WARN_RATIO):
            shrunk[n] = (p, c)
            print(f"경고: {n} 수집량 {p:,} → {c:,}건 ({(c - p) / p:+.0%}) — 직전 대비 급감",
                  flush=True)

    # 키워드 단위 0건 감지. 소스는 살아 있는데 상당수 키워드가 빈손으로 끝나는
    # 경우를 잡는다 — 속도 제한에 걸리면 예외가 없어 이 모양으로만 드러난다.
    # 수집량이 함께 줄었을 때만 경고한다. 0건 키워드가 많은 게 평소 모습인
    # 소스가 있어서(WWR·고용24), 비율만 보면 매 실행 경고가 뜬다.
    sparse = {}
    for n, (e, a) in sparse_stats.items():
        if not a or n in dead or e / a < EMPTY_KEYWORD_WARN_RATIO:
            continue
        p, c = prev_src.get(n, 0), cur_src.get(n, 0)
        if p < SOURCE_DROP_MIN_PREV or c >= p * (1 - SPARSE_NEEDS_DROP_RATIO):
            continue  # 비교 기준이 없거나, 수집량은 멀쩡하다 (평소 모습)
        sparse[n] = (e, a)
        print(f"경고: {n} 키워드 {e}/{a}개({e / a:.0%})가 0건이고 수집량도 "
              f"{p:,} → {c:,}건 — 속도제한·차단 의심", flush=True)

    # 동결 검사가 급감 가드보다 먼저여야 한다. 동결된 실행은 수집이 중간에 끊겨
    # 언제나 급감처럼 보이는데, 급감 가드가 먼저 걸리면 원인을 '소스 차단'으로
    # 잘못 짚고 FORCE_WRITE=1을 권한다 — 그대로 따르면 멀쩡한 파일이 반쪽 결과로
    # 덮인다. 2026-12-12 실행이 418분 절전 뒤 정확히 그 메시지를 내보냈다.
    #
    # 수집이 예산 안에 끝났어도 통합·스코어링 도중에 잠들었다 깨어난 경우가 있어서,
    # 파일에 손대기 전 마지막 관문으로 여기 둔다.
    checkpoint("저장 직전")

    # 급감 가드: 소스 차단/부분 실패로 쪼그라든 결과가 멀쩡한 파일을 덮어쓰는 것을 막는다
    prev = previous_row_count()
    if prev and len(merged) < prev * SHRINK_GUARD_RATIO and not force_write:
        raise RuntimeError(
            f"통합 결과가 {prev:,}건에서 {len(merged):,}건으로 급감해 저장을 중단했습니다. "
            f"소스 차단이나 부분 실패가 의심됩니다. 키워드 실패: {failures}. "
            f"의도한 결과라면 FORCE_WRITE=1 로 다시 실행하세요."
        )

    backup_previous()
    print(f"통합 {len(merged)}건 저장", flush=True)
    merged.to_csv(BASE_DIR / "all_jobs.csv", index=False, encoding="utf-8-sig")
    merged.to_json(BASE_DIR / "all_jobs.json", orient="records", force_ascii=False, indent=2)

    merged.attrs["failures"] = failures
    merged.attrs["dead_sources"] = dead
    merged.attrs["sparse_sources"] = sparse
    merged.attrs["shrunk_sources"] = shrunk
    return merged


if __name__ == "__main__":
    main()
