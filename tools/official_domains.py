"""공식 출처 판정의 단일 기준 (fetch_page·naver_search가 함께 쓴다).

공식 = 정부 도메인 규칙(GOV_DOMAINS와 그 하위) 또는 시작 목록(DEFAULT_ALLOW) + ALLOWED_DOMAINS 환경변수
+ 승인된 공식 후보(schedule_cache_store). 페이지 내용 점수(likely)는 공식 판정에 쓰지 않는다.
"""
from __future__ import annotations

import json
import os
import time

# 시작 공식 목록 (시험 주관·시행 기관)
DEFAULT_ALLOW: list[str] = [
    "q-net.or.kr", "hrdkorea.or.kr", "kuksiwon.or.kr", "kywa.or.kr", "kofia.or.kr",
    "toeic.co.kr", "toeicswt.co.kr", "opic.or.kr", "teps.or.kr", "hsk-korea.co.kr", "jlpt.or.kr",
    "korcham.net", "kpc.or.kr", "hanja.re.kr", "dataq.or.kr",
    "ihd.or.kr",  # 한국정보통신진흥협회 자격검정 (2026-12-07 사용자 요청)
    # 해외 기관이 직접 운영하는 시험 (2026-12-06 사용자 확인). 하위 도메인까지 공식이라 amazon.com·google.com·idp.com 전체는 넣지 않는다.
    "aws.amazon.com", "cloud.google.com", "learn.microsoft.com", "pmi.org", "cfainstitute.org", "ets.org",
    "ielts.org", "ielts.idp.com", "ieltskorea.org",  # IDP 아이엘츠 한국: ielts.idp.com/korea → ieltskorea.org
    "comptia.org", "isc2.org", "isaca.org",
    # 제외 목록(MANUAL_EXCLUDE)에 든 회사·신문사의 시험 전용 사이트 (2026-12-06 사용자 확인, WHOIS·사이트 하단 정보)
    "exam.mk.co.kr", "mktest.mk.co.kr",  # 매경TEST (mk.co.kr 전체는 제외)
    "tesat.or.kr",                       # TESAT, 등록인 (주)한국경제신문
    "aice.study",                        # AICE, 등록 기관 KT Corporation
]
GOV_DOMAINS = ("go.kr", "korea.kr", "gov.kr")
UNOFFICIAL_NOTE = "비공식 출처: 시험 날짜·접수 기간·합격 발표일·시험장의 근거로 쓰지 말 것"
DATA_DIR = os.environ.get("OFFICIAL_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
REGISTRY_PATH = os.path.join(DATA_DIR, "official_registry.json")    # 2단계: 국가공인 민간자격 관리기관 (official_registry.py가 씀)
SEEN_LOG = os.path.join(DATA_DIR, "unofficial_hosts.jsonl")         # 3단계: 도구가 비공식으로 본 도메인 (주간 점검이 셈)
# 누구나 하위 페이지·하위 도메인을 만들 수 있는 곳: 명단에 있어도 공식으로 넣지 않는다
OPEN_HOSTS = ("naver.com", "naver.me", "daum.net", "kakao.com", "tistory.com", "google.com", "blogspot.com",
              "youtube.com", "instagram.com", "facebook.com", "wordpress.com", "wixsite.com", "wix.com", "weebly.com",
              "modoo.at", "imweb.me", "creatorlink.net", "cafe24.com", "notion.site", "github.io", "netlify.app",
              "vercel.app", "linktr.ee", "band.us", "kr.object.ncloudstorage.com", "amazonaws.com")


def host_in(hostname: str, domains) -> bool:
    h = (hostname or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def approved_domains() -> set[str]:
    try:
        import schedule_cache_store as cache_store
        return set(cache_store.list_approved_domains())
    except Exception:  # 보관함을 못 읽어도 시작 목록·정부 규칙으로는 판정한다
        return set()


# 사람이 정한 제외 목록: 명단(2단계)에 있어도 공식으로 보지 않는다. 회사·신문사 전체 도메인처럼 시험 안내 밖의 글이 많은 곳.
MANUAL_EXCLUDE = frozenset({"hankyung.com", "mk.co.kr", "kt.com"})  # 2026-12-06 사용자 결정
_registry_cache: tuple[float, frozenset] = (-1.0, frozenset())


def registry_domains() -> frozenset:
    """2단계 자동 반영 목록. 파일이 바뀌었을 때만 다시 읽는다."""
    global _registry_cache
    try:
        mtime = os.path.getmtime(REGISTRY_PATH)
        if mtime != _registry_cache[0]:
            with open(REGISTRY_PATH, encoding="utf-8") as f:
                _registry_cache = (mtime, frozenset(e["domain"] for e in json.load(f).get("auto", [])) - MANUAL_EXCLUDE)
        return _registry_cache[1]
    except Exception:  # 파일이 없거나 깨져도 시작 목록·정부 규칙으로는 판정한다
        return frozenset()


def allowed_domains(approved: set[str] | None = None) -> set[str]:
    env = {d.strip().lower() for d in os.environ.get("ALLOWED_DOMAINS", "").split(",") if d.strip()}
    return {d.lower() for d in DEFAULT_ALLOW} | env | registry_domains() | (approved_domains() if approved is None else approved)


def log_seen(tool: str, hosts) -> None:
    """비공식으로 판정한 도메인을 남긴다 (3단계 후보 집계용). 기록 실패는 응답에 영향을 주지 않는다."""
    hosts = sorted({(h or "").lower().removeprefix("www.") for h in hosts if h})
    if not hosts:
        return
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(SEEN_LOG, "a", encoding="utf-8") as f:
            f.writelines(json.dumps({"at": at, "tool": tool, "host": h}, ensure_ascii=False) + "\n" for h in hosts)
    except OSError:
        pass


def is_official_host(hostname: str, approved: set[str] | None = None) -> bool:
    return host_in(hostname, GOV_DOMAINS) or host_in(hostname, allowed_domains(approved))
