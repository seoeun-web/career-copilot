"""search_exam_docs_filter_v3.py 로컬 테스트. v3 파일의 실제 줄을 검색 결과처럼 넣는다.

python3 test_search_exam_docs_filter_v3.py [v3 폴더]   (기본: ~/Downloads/rag_자격증_업로드_v3)
검색 결과는 두 방식으로 흉내 낸다: all = 159줄 전부(필터만으로 걸러지는지), top10 = 글자 겹침 상위 10줄(실제 top-k 10과 비슷하게).
"""
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from search_exam_docs_filter_v3 import NO_RESULT, _fields, main  # noqa: E402

V3 = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/Downloads/rag_자격증_업로드_v3")
ROWS = [l.strip() for f in sorted(glob.glob(os.path.join(V3, "*.txt"))) for l in open(f, encoding="utf-8") if l.strip()]
assert len(ROWS) == 159, len(ROWS)


def top10(q):
    grams = lambda s: {s[i:i + 2] for i in range(len(s) - 1)}
    g = grams(q.replace(" ", ""))
    return sorted(ROWS, key=lambda r: -len(g & grams(r.replace(" ", ""))))[:10]


def keys(text):
    if text == NO_RESULT:
        return []
    return [(_fields(c)["종목"], _fields(c)["회차"], _fields(c)["구분"]) for c in text.split("\n\n---\n\n")]


# 질문 → 기대 (종목, 회차, 구분) 목록 (all 기준). 빈 목록 = 검색 결과 없음
CASES = [
    ("기능장 80회 시험일", [("기능장", "80", "정기"), ("기능장", "80", "추가접수")]),
    ("기능사 80회 시험일", []),
    ("기능사 88회", []),
    ("기능장 80회랑 기능사 8회", [("기능사", "8", "상시"), ("기능장", "80", "정기"), ("기능장", "80", "추가접수")]),
    ("변리사 63회 1차", []),
    ("63회 시험일", []),
    ("기능장 일정", [("기능장", "79", "정기"), ("기능장", "79", "추가접수"), ("기능장", "80", "정기"), ("기능장", "80", "추가접수")]),
    ("오늘 서울 날씨", []),
    # 추가 확인
    ("산업기사 1회 일정", []),
    ("기사 1회 추가접수", [("기사", "1", "추가접수")]),
    ("기능사 1회 정기 접수", [("기능사", "1", "정기")]),
    ("제80회 기능장", [("기능장", "80", "정기"), ("기능장", "80", "추가접수")]),
]

if __name__ == "__main__":
    fails = 0
    print(f"| 질문 | all(159줄) | top10 | 판정 |\n|---|---|---|---|")
    for q, want in CASES:
        got_all = sorted(keys(main([{"content": r} for r in ROWS], q)["text"]))
        got_10 = sorted(keys(main([{"content": r} for r in top10(q)], q)["text"]))
        ok = got_all == sorted(want) and set(got_10) <= set(want)  # top10은 검색이 놓친 줄만큼 적을 수 있다
        fails += not ok
        fmt = lambda g: "검색 결과 없음" if not g else ", ".join(f"{s} {r}회 {k}" for s, r, k in g)
        print(f"| {q} | {fmt(got_all)} | {fmt(got_10)} | {'✅' if ok else '❌'} |")
    assert fails == 0, f"{fails}개 실패"
