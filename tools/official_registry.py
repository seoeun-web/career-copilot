"""공식 도메인 2단계: 한국직업능력연구원_민간자격등록정보(data.go.kr 15075600, odcloud)에서
국가공인이면서 현재 유효한 민간자격의 관리기관 홈페이지 도메인을 공식 목록에 자동으로 넣는다.

- 자동 반영(auto): 공인여부=공인 + 현재상태=유효(등록) + 큰 도메인(OPEN_HOSTS) 아님
- 나머지 등록 민간자격(candidates): 자동으로 넣지 않고 3단계 후보 판단 근거로만 둔다 (주간 점검이 씀)
- 결과: data/official_registry.json, 바뀐 내용: data/official_registry_log.jsonl (추가·제외 도메인)
- 키: DATA_GO_KR_SERVICE_KEY (활용신청 필요)
- OFFICIAL_REGISTRY_APPLY=0: 바뀐 내용(added·removed)만 로그에 남기고 공식 목록 파일은 바꾸지 않는다 (applied: false)
- official_domains.MANUAL_EXCLUDE: 사람이 정한 제외 목록. 명단에 있어도 auto에 넣지 않고 candidates로 보낸다

    python3 official_registry.py            # 가져와서 반영, 추가된 도메인 출력
    python3 official_registry.py --dry-run  # 반영하지 않고 무엇이 바뀌는지만
    python3 official_registry.py --self-test
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request

import official_domains as _od

DOCS_URL = "https://infuser.odcloud.kr/oas/docs?namespace=15075600/v1"
API_BASE = "https://api.odcloud.kr/api"
LOG_PATH = os.path.join(_od.DATA_DIR, "official_registry_log.jsonl")
PER_PAGE = 1000
# 칸 이름·값은 2026-12-06 실제 응답(20260630 데이터셋, 87,478행)으로 확인함
F_STATE, F_CERT, F_HOME, F_ORG, F_NAME = "현재상태", "공인여부", "기관홈페이지", "자격관리기관", "자격명"
VALID_STATES = {"등록완료"}  # 그 밖: 등록폐지·등록취소
CERT_YES = {"공인", "부분공인"}  # 그 밖: 등록(공인 아님). 부분공인 = 일부 등급만 국가공인


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "career-copilot-official-registry"})
    for i in range(3):  # odcloud가 가끔 읽기 시간 초과를 낸다
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except (TimeoutError, OSError):
            if i == 2:
                raise
            time.sleep(5 * (i + 1))


def latest_dataset_path(docs: dict) -> tuple[str, str]:
    """swagger에서 가장 최신 기준일(요약 끝 _YYYYMMDD) 데이터셋 경로를 고른다."""
    best = max(docs["paths"].items(), key=lambda kv: (kv[1]["get"].get("summary") or "")[-8:])
    return best[0], (best[1]["get"].get("summary") or "")[-8:]


def fetch_rows(key: str, path: str) -> list[dict]:
    rows, page = [], 1
    while True:
        q = urllib.parse.urlencode({"serviceKey": key, "page": page, "perPage": PER_PAGE})
        d = _get(f"{API_BASE}{path}?{q}")
        if "data" not in d:
            raise RuntimeError(f"응답 이상: {str(d)[:200]}")
        rows += d["data"]
        if page * PER_PAGE >= int(d.get("totalCount") or 0) or not d["data"]:
            return rows
        page += 1


def base_host(url: str) -> str | None:
    u = (url or "").strip()
    if not u or u in ("-", "없음"):
        return None
    if "://" not in u:
        u = "http://" + u
    try:
        h = (urllib.parse.urlsplit(u).hostname or "").lower().rstrip(".")
    except ValueError:  # 실제 값에 전각 물음표 등 깨진 주소가 있음
        return None
    h = h.removeprefix("www.")
    if "." not in h or h.replace(".", "").isdigit():
        return None
    return h


def classify(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """(auto, candidates, skipped_open) — 도메인별로 기관·자격명을 모은다."""
    auto, cand, opened = {}, {}, {}
    for r in rows:
        h = base_host(str(r.get(F_HOME) or ""))
        if not h or str(r.get(F_STATE) or "").strip() not in VALID_STATES:
            continue
        open_host = _od.host_in(h, _od.OPEN_HOSTS)
        certified = str(r.get(F_CERT) or "").strip() in CERT_YES and h not in _od.MANUAL_EXCLUDE  # 제외 목록은 후보로
        bucket = opened if open_host else (auto if certified else cand)
        e = bucket.setdefault(h, {"domain": h, "기관": set(), "자격명": set()})
        e["기관"].add(str(r.get(F_ORG) or "").strip())
        e["자격명"].add(str(r.get(F_NAME) or "").strip())
    cand = {h: e for h, e in cand.items() if h not in auto}
    out = lambda b: [{"domain": e["domain"], "기관": sorted(x for x in e["기관"] if x), "자격명": sorted(x for x in e["자격명"] if x)}
                     for e in sorted(b.values(), key=lambda e: e["domain"])]
    return out(auto), out(cand), out(opened)


def load_previous() -> dict:
    try:
        with open(_od.REGISTRY_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def run(dry_run: bool = False) -> dict:
    key = os.environ.get("DATA_GO_KR_SERVICE_KEY")
    if not key:
        raise SystemExit("DATA_GO_KR_SERVICE_KEY 없음")
    path, as_of = latest_dataset_path(_get(DOCS_URL))
    auto, cand, opened = classify(fetch_rows(key, path))
    if not auto:  # 칸 이름이 바뀌었거나 응답이 비면 기존 목록을 지우지 않는다
        raise SystemExit("자동 반영할 도메인이 0개: 칸 이름·값을 확인하세요 (기존 목록 유지)")
    prev = {e["domain"] for e in load_previous().get("auto", [])}
    now = {e["domain"] for e in auto}
    change = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "dataset": path, "as_of": as_of,
              "added": sorted(now - prev), "removed": sorted(prev - now), "auto": len(now), "candidates": len(cand),
              "skipped_open_hosts": [e["domain"] for e in opened]}
    # OFFICIAL_REGISTRY_APPLY=0이면 바뀐 내용만 기록하고 공식 목록 파일은 그대로 둔다 (발표 전 고정)
    apply = not dry_run and os.environ.get("OFFICIAL_REGISTRY_APPLY", "1") != "0"
    change["applied"] = apply
    if not dry_run and not apply:
        os.makedirs(_od.DATA_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(change, ensure_ascii=False) + "\n")
    if apply:
        os.makedirs(_od.DATA_DIR, exist_ok=True)
        tmp = _od.REGISTRY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"dataset": path, "as_of": as_of, "fetched_at": change["at"], "auto": auto, "candidates": cand,
                       "skipped_open_hosts": opened}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _od.REGISTRY_PATH)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(change, ensure_ascii=False) + "\n")
    return change


def self_test() -> None:
    assert base_host("http://www.Kpc.or.kr/main") == "kpc.or.kr"
    assert base_host("kacpta.or.kr") == "kacpta.or.kr"
    assert base_host("cafe.naver.com？x") is None
    assert base_host("-") is None and base_host("http://1.2.3.4") is None
    rows = [
        {F_STATE: "등록완료", F_CERT: "공인", F_HOME: "https://www.a.or.kr", F_ORG: "A협회", F_NAME: "A자격"},
        {F_STATE: "등록완료", F_CERT: "공인", F_HOME: "a.or.kr/x", F_ORG: "A협회", F_NAME: "A2자격"},
        {F_STATE: "등록완료", F_CERT: "등록", F_HOME: "http://b.co.kr", F_ORG: "B", F_NAME: "B자격"},
        {F_STATE: "등록완료", F_CERT: "등록", F_HOME: "http://a.or.kr", F_ORG: "A협회", F_NAME: "A3자격"},  # 공인 도메인과 같으면 후보에서 뺌
        {F_STATE: "등록폐지", F_CERT: "공인", F_HOME: "http://c.or.kr", F_ORG: "C", F_NAME: "C자격"},
        {F_STATE: "등록완료", F_CERT: "공인", F_HOME: "https://blog.naver.com/x", F_ORG: "D", F_NAME: "D자격"},
        {F_STATE: "등록완료", F_CERT: "공인", F_HOME: "", F_ORG: "E", F_NAME: "E자격"},
    ]
    auto, cand, opened = classify(rows)
    assert [e["domain"] for e in auto] == ["a.or.kr"] and auto[0]["자격명"] == ["A2자격", "A자격"], auto
    assert [e["domain"] for e in cand] == ["b.co.kr"], cand
    assert [e["domain"] for e in opened] == ["blog.naver.com"], opened
    a2, c2, _ = classify([{F_STATE: "등록완료", F_CERT: "공인", F_HOME: "https://www.hankyung.com", F_ORG: "한국경제신문", F_NAME: "TESAT"}])
    assert a2 == [] and [e["domain"] for e in c2] == ["hankyung.com"]
    docs = {"paths": {"/x/1": {"get": {"summary": "민간자격등록정보_20251231"}}, "/x/2": {"get": {"summary": "민간자격등록정보_20260630"}}}}
    assert latest_dataset_path(docs) == ("/x/2", "20260630")
    print("official_registry OK")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        c = run(dry_run="--dry-run" in sys.argv)
        print(json.dumps(c, ensure_ascii=False, indent=1))
