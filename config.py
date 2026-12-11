# JobScope 공통 설정
# 키워드를 직군(카테고리)별로 관리 -> 대시보드에서 직군 필터로 사용됨

import os

# 직군별 검색 키워드
# 새 키워드를 추가하고 싶으면 해당 직군 리스트에 넣으면 끝
KEYWORDS = {
    "IBD": ["IBD", "IB", "투자은행", "M&A", "ECM", "DCM", "기업금융", "인수합병"],
    "CFA": ["CFA"],
    "애널리스트": ["애널리스트", "Analyst", "리서치센터", "Equity Research", "크레딧"],
    "증권": ["증권", "자산운용", "펀드매니저", "IPO", "트레이딩"],
    "컨설팅": ["전략컨설팅", "경영컨설팅"],
    "AI": ["AI", "인공지능", "머신러닝", "ML", "딥러닝", "데이터사이언스", "LLM",
           "openCV", "컴퓨터비전"],
    "AI오케스트레이션": ["AI 오케스트레이션", "AI Agent", "AI 에이전트",
                    "MLOps", "LLMOps", "RAG", "LangChain"],
    "AX/DX": ["AX", "AI 전환", "디지털전환", "DX"],
    # CRM 플랫폼·비즈니스 분석 직군. "BA" 단독은 너무 짧아 오탐이 많으므로 넣지 않는다.
    #
    # 채용사이트는 제목이 아니라 공고 본문까지 검색하므로, 'Salesforce' 한 단어로는
    # "Salesforce 사용 경험 우대"라고 적힌 영업·마케팅 공고가 대부분 딸려온다.
    # 2026-12-10 수집분 기준 'Salesforce' 249건 중 제목 적중은 16건뿐이었고,
    # 'SFDC' 44건은 제목 적중 0건이라 제외했다.
    # 아래 플랫폼 전용어는 영업 공고가 잘 섞이지 않는다. 'Sales Cloud'는 'Sales'
    # 때문에 영업 공고를 그대로 끌고 와서 넣지 않았다.
    "CRM/BA": ["Salesforce", "세일즈포스", "CRM",
               "Salesforce Admin", "Salesforce Developer",
               "Marketing Cloud", "Service Cloud", "Apex",
               "Business Analyst", "비즈니스 애널리스트"],
}

# 키워드 -> 직군 역매핑 (예: "M&A" -> "IBD")
KEYWORD_TO_CATEGORY = {kw: cat for cat, kws in KEYWORDS.items() for kw in kws}

# 전체 키워드 리스트 (중복 제거, 순서 유지)
ALL_KEYWORDS = list(dict.fromkeys(kw for kws in KEYWORDS.values() for kw in kws))

# 키워드당 크롤링할 최대 페이지 수 (환경변수로 조절 가능)
MAX_PAGES = int(os.environ.get("MAX_PAGES", "10"))


# ── 스코어링 / 알림 설정 ──────────────────────────────

# 1. 관심 회사 워치리스트 (회사명 부분일치, 대소문자 무시)
#    ★ 본인 타깃 회사로 자유롭게 수정하세요
WATCHLIST = [
    # Big4 회계법인
    "삼일", "삼정", "한영", "안진",
    # 전략컨설팅
    "맥킨지", "McKinsey", "BCG", "베인", "Bain", "커니", "Kearney", "올리버와이만",
    # 증권사
    "미래에셋", "NH투자", "한국투자", "KB증권", "삼성증권",
    "신한투자", "하나증권", "키움", "대신증권", "메리츠",
    # 신용평가사
    "한국신용평가", "나이스신용평가", "NICE평가", "한국기업평가",
]

# 2. 내 무기 키워드 (공고 제목 가점 + JD 상세 매칭에 사용)
#    ★ 본인 스펙에 맞게 수정하세요
MY_SKILLS = ["CPA", "CFA", "Python", "SQL", "머신러닝", "신용평가", "크레딧",
             "밸류에이션", "재무모델링", "회계", "리서치", "OpenCV", "데이터 분석"]

# 3. 직군 가중치 (높을수록 우선 — 점수 = 가중치×10 + 가점들)
CATEGORY_WEIGHTS = {
    "IBD": 3, "애널리스트": 3, "증권": 3,
    "CFA": 2, "컨설팅": 2, "AI": 2,
    "AI오케스트레이션": 1, "AX/DX": 1, "CRM/BA": 2,
}

# 4. 노이즈 필터: 공고 제목에 이 단어가 들어있으면 수집에서 제외
EXCLUDE_TITLE_KEYWORDS = [
    "보험설계", "보험영업", "지점영업", "영업사원", "텔레마케팅",
    "카드모집", "대출상담", "방문판매", "택배", "물류센터", "아르바이트",
]
