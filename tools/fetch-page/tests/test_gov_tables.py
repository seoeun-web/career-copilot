"""공무원 시험 일정: 행 제목에 차수 붙이기, 공채 별칭, 보도자료 본문 칸 (네트워크 없음)."""
import os
import sys
import tempfile
from datetime import date

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-gov-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

TODAY = date(2026, 11, 24)


def run(html, name):
    ex = S._Explorer("https://x.go.kr/", "https://x.go.kr/", name, set(), None, TODAY, None)
    page = S.parse_page(html)
    evs, _ = S._extract_events_from_page(page, ex.spans_fn(True))
    return S.assess(evs, name, page.page_title, TODAY)


YEARLY = """<table><tr><th>시험명</th><th>원서접수</th><th>구분</th><th>시험장소 공고일</th><th>시험일</th><th>합격자 발표일</th></tr>
<tr><td rowspan="2">7급 공개경쟁채용시험</td><td rowspan="2">2027.7.12. ~ 7.16.</td><td>제1차시험</td><td>2027.7.30.</td><td>2027.8.7.</td><td>2027.9.1.</td></tr>
<tr><td>제2차시험</td><td>2027.9.1.</td><td>2027.9.18.</td><td>2027.10.27.</td></tr>
<tr><td>9급 공개경쟁채용시험</td><td>2027.2.1. ~ 2.5.</td><td>필기시험</td><td>2027.3.12.</td><td>2027.3.27.</td><td>2027.4.30.</td></tr></table>"""
a = run(YEARLY, "7급 공채")
assert a["exam_matched"] and a["complete"]  # 공채 = 공개경쟁채용
rows = {(e["row"], e["start"]) for e in a["events"] if e["label"] == "시험일"}
assert rows == {("7급 공개경쟁채용시험 제1차시험", "2027-08-07"), ("7급 공개경쟁채용시험 제2차시험", "2027-09-18")}, rows

BODY = ("내년도 5급 및 외교관후보자 1차 시험은 공직적격성평가 '심화' 성적으로 대체된다. 평가 '심화'는 2월 27일 시행된다. "
        "상·중·하 문항별 '심화'는 3.5, 2.5, 1.5점 배점이다. 5급 공채 수험생은 3월 4일부터 8일까지 원서를 제출해야 한다. " * 3)
PRESS = ("<table><caption>보도자료 상세</caption><tr><th scope='row'>제목</th><td colspan='3'>내년도 국가공무원 시험 일정 발표</td></tr>"
         "<tr><th scope='row'>작성일</th><td>2026-11-05</td><th scope='row'>조회수</th><td>7629</td></tr>"
         f"<tr><td colspan='4'>{BODY}</td></tr></table>")  # 인사처 게시판 보기 화면 구조
a = run(PRESS, "5급 공채")
starts = [e["start"] for e in a["events"]]
assert "2월 27일" in starts and "3월 4일" in starts  # 이름이 앞 문장에만 있는 날짜도 함께
assert not any(s.startswith(("3월 5일", "2월 5일", "1월 5일")) for s in starts)  # 배점 3.5점은 날짜가 아님
ev = next(e for e in a["events"] if e["start"] == "2월 27일")
assert ev["label"] != "제목" and "1차 시험" in ev["context"]  # 칸 제목이 아니라 문장 문맥
print("ok")
