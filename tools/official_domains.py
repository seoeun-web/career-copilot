"""공식 출처 판정의 단일 기준 (fetch_page·naver_search가 함께 쓴다).

공식 = 정부 도메인 규칙(GOV_DOMAINS와 그 하위) 또는 시작 목록(DEFAULT_ALLOW) + ALLOWED_DOMAINS 환경변수
+ 승인된 공식 후보(schedule_cache_store). 페이지 내용 점수(likely)는 공식 판정에 쓰지 않는다.
"""
from __future__ import annotations

import os

# 시작 공식 목록 (시험 주관·시행 기관)
DEFAULT_ALLOW: list[str] = [
    "q-net.or.kr", "hrdkorea.or.kr", "kuksiwon.or.kr", "kywa.or.kr", "kofia.or.kr",
    "toeic.co.kr", "toeicswt.co.kr", "opic.or.kr", "teps.or.kr", "hsk-korea.co.kr", "jlpt.or.kr",
    "korcham.net", "kpc.or.kr", "hanja.re.kr", "dataq.or.kr",
    # 해외 기관이 직접 운영하는 시험 (2026-12-06 사용자 확인). 하위 도메인까지 공식이라 amazon.com·google.com·idp.com 전체는 넣지 않는다.
    "aws.amazon.com", "cloud.google.com", "learn.microsoft.com", "pmi.org", "cfainstitute.org", "ets.org",
    "ielts.org", "ielts.idp.com", "ieltskorea.org",  # IDP 아이엘츠 한국: ielts.idp.com/korea → ieltskorea.org
    "comptia.org", "isc2.org", "isaca.org",
]
GOV_DOMAINS = ("go.kr", "korea.kr", "gov.kr")
UNOFFICIAL_NOTE = "비공식 출처: 시험 날짜·접수 기간·합격 발표일·시험장의 근거로 쓰지 말 것"


def host_in(hostname: str, domains) -> bool:
    h = (hostname or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def approved_domains() -> set[str]:
    try:
        import schedule_cache_store as cache_store
        return set(cache_store.list_approved_domains())
    except Exception:  # 보관함을 못 읽어도 시작 목록·정부 규칙으로는 판정한다
        return set()


def allowed_domains(approved: set[str] | None = None) -> set[str]:
    env = {d.strip().lower() for d in os.environ.get("ALLOWED_DOMAINS", "").split(",") if d.strip()}
    return {d.lower() for d in DEFAULT_ALLOW} | env | (approved_domains() if approved is None else approved)


def is_official_host(hostname: str, approved: set[str] | None = None) -> bool:
    return host_in(hostname, GOV_DOMAINS) or host_in(hostname, allowed_domains(approved))
