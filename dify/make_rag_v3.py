"""rag_자격증_문서/*.txt → v3 한 줄 형식 (종목 | 분류 | 연도 | 회차 | 구분 | 원서접수 | 시험일 | 합격자 발표일 | 원문 링크).

서비스 에이전트(search_exam_docs)용. 과제 챗봇은 v2 지식베이스를 그대로 쓴다.
사용: python3 make_rag_v3.py ~/Downloads/rag_자격증_문서 ~/Downloads/rag_자격증_업로드_v3

원본 한계(Q-Net을 종목코드 없이 조회해서 생김):
- 전문자격은 개별 시험명이 없다 → 종목: 전문자격(계열 공통). 같은 회차·구분이라도 날짜가 다르면 서로 다른 시험이다.
- 원본 회차 0 → 회차 "-"(번호로는 검색되지 않음).
"""
import os
import re
import sys
from collections import defaultdict


def ymd(s):
    s = s.strip()
    m = re.match(r"(\d{4})-?(\d{2})-?(\d{2})", s)
    return f"{m[1]}-{m[2]}-{m[3]}" if m else s


def period(s):
    a, _, b = s.partition("~")
    a, b = ymd(a), ymd(b) if b else ""
    return a if not b or a == b else f"{a} ~ {b}"


def parse_title(t):
    t = re.sub(r"\s+", " ", t.replace(" ", " ")).strip()
    if m := re.fullmatch(r"국가기술자격 (\S+) \((\d{4})년도 제(\d+)회\)", t):
        return dict(종목=m[1], 분류="국가기술자격", 연도=m[2], 회차=m[3], 구분="정기")
    if m := re.fullmatch(r"전문자격 \((\d{4})년도 (\d+)회 (.+)\)", t):
        return dict(종목="전문자격(계열 공통)", 분류="국가전문자격", 연도=m[1], 회차=m[2], 구분=m[3])
    if m := re.fullmatch(r"(\d{4})년 정기 (\S+) (\d+)회", t):
        return dict(종목=m[2], 분류="국가기술자격", 연도=m[1], 회차=m[3], 구분="정기")
    if "공모전" in t:
        y = re.match(r"(\d{4})", t)
        return dict(종목=t, 분류="공모전", 연도=y[1] if y else "", 회차="-", 구분="-")
    raise ValueError(f"모르는 제목 형식: {t}")


def parse_doc(text):
    lines = [l.strip() for l in text.splitlines() if l.strip() and l.strip() != "---"]
    rec = parse_title(lines[0].lstrip("# "))
    kv = {}
    for l in lines[1:]:
        for part in l.split(", "):
            k, sep, v = part.partition(":")
            if sep:
                kv[k.strip()] = v.strip()
    if "접수시작" in kv:  # 공모전: "2026-05-22 17:00" 형식
        kv["원서접수"] = f"{kv['접수시작'][:10]} ~ {kv.get('접수종료', '')[:10]}"
    rec["원서접수"] = period(kv.get("원서접수", ""))
    rec["시험일"] = period(kv.get("시험일", "")) or "-"
    rec["합격자 발표일"] = ymd(kv.get("합격자 발표일", "")) or "-"
    rec["원문 링크"] = kv.get("원문 링크", "")
    if rec["회차"] == "0":  # 원본이 제0회: 의미 불명이라 번호로 매칭되지 않게 한다
        rec["회차"], rec["구분"] = "-", "회차 미상"
    # 기능사 상시(CBT) 시험은 발표일 = 시험 시작일이고, 정기 시험과 같은 회차 번호(1~4)를 쓴다
    elif rec["분류"] == "국가기술자격" and rec["구분"] == "정기" and rec["합격자 발표일"] == rec["시험일"][:10]:
        rec["구분"] = "상시"
    return rec


def mark_extra(recs):
    # 접수기간만 다르고 나머지가 같으면 이른 쪽 = 정기, 늦은 쪽 = 추가(빈자리) 접수
    # (career-copilot-api app/schedule.py from_tech와 같은 규칙)
    groups = defaultdict(list)
    for r in recs:
        if r["분류"] != "공모전" and r["회차"] != "-":
            groups[(r["종목"], r["연도"], r["회차"], r["구분"], r["시험일"], r["합격자 발표일"])].append(r)
    for g in groups.values():
        g.sort(key=lambda r: r["원서접수"])
        for r in g[1:]:
            r["구분"] = "추가접수" if r["구분"] == "정기" else f"{r['구분']}·추가접수"


FIELDS = ["종목", "분류", "연도", "회차", "구분", "원서접수", "시험일", "합격자 발표일", "원문 링크"]


def line(r):
    return " | ".join(f"{k}: {r[k]}" for k in FIELDS)


def bucket(r):
    if r["분류"] == "국가전문자격":
        return "전문자격_시험일정"
    if r["종목"] == "기능사":
        return "국가기술자격_기능사_시험일정"
    if r["종목"] in ("기사", "기술사", "기능장"):
        return "국가기술자격_기사_기술사_기능장_시험일정"
    return "과정평가형_일학습병행_공모전_일정"


def selftest():
    r = parse_doc("# 국가기술자격 기능장 (2026년도 제80회)\n\n원서접수: 20260621 ~ 20260622\n시험일: 20260627 ~ 20260627\n합격자 발표일: 20260715\n\n원문 링크: https://www.q-net.or.kr\n\n---\n")
    r0 = dict(r, 원서접수="2026-06-08 ~ 2026-06-11")
    mark_extra([r, r0])
    assert line(r) == "종목: 기능장 | 분류: 국가기술자격 | 연도: 2026 | 회차: 80 | 구분: 추가접수 | 원서접수: 2026-06-21 ~ 2026-06-22 | 시험일: 2026-06-27 | 합격자 발표일: 2026-07-15 | 원문 링크: https://www.q-net.or.kr", line(r)
    assert r0["구분"] == "정기"
    p = parse_doc("# 전문자격 (2026년도 63회 1차)\n원서접수: 20260113 ~ 20260116\n시험일: 20260221 ~ 20260221\n합격자 발표일: 20260325")
    assert (p["종목"], p["분류"], p["구분"]) == ("전문자격(계열 공통)", "국가전문자격", "1차")
    w = parse_doc("# 2026년 WEST 커리어 도전 수기 공모전\n\n접수시작: 2026-05-22 17:00, 접수종료: 2026-06-22 14:00\n\n원문 링크: https://www.worldjob.or.kr")
    assert w["원서접수"] == "2026-05-22 ~ 2026-06-22" and w["시험일"] == "-" and w["분류"] == "공모전"
    a, b = dict(p), dict(p, 시험일="2026-05-01", 원서접수="2026-03-01 ~ 2026-03-05")
    mark_extra([a, b])
    assert a["구분"] == b["구분"] == "1차"  # 시험일이 다르면 다른 시험: 추가접수로 보지 않음
    s = parse_doc("# 국가기술자격 기능사 (2026년도 제1회)\n원서접수: 20260106 ~ 20260107\n시험일: 20260112 ~ 20260116\n합격자 발표일: 20260112")
    assert s["구분"] == "상시"
    z = parse_doc("# 국가기술자격 기능사 (2026년도 제0회)\n원서접수: 20260511 ~ 20260514\n시험일: 20260613 ~ 20260624\n합격자 발표일: 20260710")
    assert (z["회차"], z["구분"]) == ("-", "회차 미상")


if __name__ == "__main__":
    selftest()
    src, out = sys.argv[1], sys.argv[2]
    recs = [parse_doc(open(os.path.join(src, f), encoding="utf-8").read()) for f in sorted(os.listdir(src))]
    mark_extra(recs)
    os.makedirs(out, exist_ok=True)
    files = defaultdict(list)
    for r in sorted(recs, key=lambda r: (r["종목"], r["연도"], int(r["회차"]) if r["회차"].isdigit() else 0, r["원서접수"])):
        files[bucket(r)].append(line(r))
    for name, rows in files.items():
        with open(os.path.join(out, name + ".txt"), "w", encoding="utf-8") as f:
            f.write("\n\n".join(rows) + "\n")
        print(len(rows), name)
    print("합계", len(recs), "| 추가접수", sum("추가접수" in r["구분"] for r in recs))
