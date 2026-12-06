#!/usr/bin/env python3
"""본문 섹션 모드(sections) self-check: run `python3 tests/test_sections.py` (네트워크 없음)."""
import os
import sys
import tempfile

os.environ["OFFICIAL_DATA_DIR"] = tempfile.mkdtemp(prefix="fp-od-")
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-sections-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

MENU = "\n".join(["원서접수", "응시자격", "합격자발표", "확인서", "자료실", "응시자격서류", "고객지원"] * 3)
# 큐넷 실제 메뉴처럼 \r\n이 섞이고 줄이 조금 긴 메뉴
MENU2 = "\r\n \n".join(["응시자격서류 제출확인(기술자격)", "응시자격서류 제출확인(전문자격)", "응시자격서류 온라인 제출", "자격증발급신청 내역조회"] * 3)
BODY = ("□ 응시자격\n2급: 대학 졸업(예정)자로서 2급 청소년지도사 자격검정에 필요한 과목 모두를 전공과목으로 이수한 사람\n"
        "대학원 학위과정 수료(예정)자로서 필요한 과목을 전공과목으로 이수한 사람\n"
        "응시자격 서류심사 기준일은 서류심사 마감일이며 졸업예정자는 기한까지 졸업해야 합니다\n")

# 메뉴의 '응시자격'은 버리고 본문을 고른다
secs, missing = server.find_sections(MENU + "\n" + BODY, ["응시자격", "검정과목"])
assert missing == ["검정과목"], missing
assert secs and all(s["keyword"] == "응시자격" for s in secs), secs
assert secs[0]["text"].startswith("□ 응시자격") and "전공과목으로 이수한 사람" in secs[0]["text"], secs[0]
assert not any(s["text"].startswith("응시자격\n합격자발표") for s in secs), "메뉴 조각을 고르면 안 됨"

# 메뉴뿐이면 못 찾은 것으로 (헤드리스로 다시 그리게)
assert server.find_sections(MENU, ["응시자격"]) == ([], ["응시자격"])
assert server.find_sections(MENU2, ["응시자격"]) == ([], ["응시자격"])

# 글자 사이 공백 허용, HTML이 글자로 들어 있어도 태그를 지운다
html_text = ('&lt;p style="FONT-SIZE: 9pt"&gt;&lt;span&gt;자 격 요 건&lt;/span&gt;&lt;/p&gt;'
             '&lt;td&gt;대학 졸업 후 청소년육성업무에 종사한 경력이 2년 이상인 사람으로서 다른 법령에서 인정받은 사람&lt;/td&gt;'
             '&lt;td&gt;고등학교 졸업 후 청소년육성업무에 종사한 경력이 8년 이상인 사람으로 인정받은 사람&lt;/td&gt;')
secs, missing = server.find_sections(html_text, ["자격요건"])
assert not missing and "<" not in secs[0]["text"] and "style" not in secs[0]["text"], secs
assert "경력이 2년 이상인 사람" in secs[0]["text"], secs

# 한 제목에 최대 2군데, 전체 상한
long = "\n".join(f"검정과목 {i}\n" + ("청소년활동 청소년문화 청소년심리 및 상담 과목 설명이 이어집니다. " * 30) for i in range(5))
secs, _ = server.find_sections(long, ["검정과목"])
assert len(secs) == 2 and sum(len(s["text"]) for s in secs) <= server.SECTIONS_TOTAL, [len(s["text"]) for s in secs]

# 입력 검사: url·제목 필요, https만, 다른 사이트로 넘어가지 않음
assert server.read_sections("", ["응시자격"])["success"] is False
assert "1~5개" in server.read_sections("https://www.q-net.or.kr/x", [" ", ""])["message"]
assert "1~5개" in server.read_sections("https://www.q-net.or.kr/x", [{"keywords": ["변경"]}, {"title": " "}])["message"]
assert "https" in server.read_sections("http://www.q-net.or.kr/x", ["응시자격"])["message"]


# PDF 공고문: 문서 본문에서 찾는다 (urlopen·문서 추출은 가짜)
class FakeResp:
    def __init__(self, body):
        self.body, self.headers = body, type("H", (), {"get_content_charset": lambda self: None})()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return "https://www.q-net.or.kr/notice/2027_plan.pdf"

    def read(self, n):
        return self.body


server._opener = lambda no_redirect=False: type("O", (), {"open": staticmethod(lambda req, timeout=None: FakeResp(b"%PDF-1.7 fake"))})()
server._polite_wait = lambda url: None
server._documents.extract_document = lambda body: ("pdf", "2027년도 시행계획\n" + BODY.replace("□ 응시자격", "4. 응시자격 및 서류심사"), False)
r = server.read_sections("https://www.q-net.or.kr/notice/2027_plan.pdf", ["서류심사", "응시자격"])
assert r["상태"] == "읽음" and r["method"] == "pdf" and not r["missing"], r
assert r["sections"][0]["keyword"] == "서류심사" and "서류심사" in r["sections"][0]["text"], r["sections"]
# 객체 배열로 와도 같은 결과 (Dify 모델이 [{"title": …, "keywords": […]}] 로 보낸 실제 사례)
r2 = server.read_sections("https://www.q-net.or.kr/notice/2027_plan.pdf",
                          [{"title": "서류심사", "keywords": ["2급"]}, {"keyword": "응시자격"}, "서류심사"])  # 객체·문자열 섞임
assert [s["keyword"] for s in r2["sections"]] == [s["keyword"] for s in r["sections"]] and not r2["missing"], r2
r3 = server.read_sections("https://www.q-net.or.kr/notice/2027_plan.pdf", [{"title": "서류심사"}, {"title": "응시자격"}])
assert [s["keyword"] for s in r3["sections"]] == [s["keyword"] for s in r["sections"]] and not r3["missing"], r3
server._documents.extract_document = lambda body: ("pdf", None, True)
r = server.read_sections("https://www.q-net.or.kr/notice/2027_plan.pdf", ["응시자격"])
assert r["상태"] == "읽을 수 없음" and "이미지" in r["message"], r

# 분량 공평 분배: 앞 제목이 상한을 다 써도 뒤 제목이 잘리지 않는다
many = "\n".join(f"{h}\n" + ("이 제목의 본문 설명이 길게 이어지는 문장입니다. " * 80) for h in ["응시자격", "서류심사", "검정과목", "응시수수료", "일정"] * 2)
secs, missing = server.find_sections(many, ["응시자격", "서류심사", "검정과목", "응시수수료", "일정"])
assert not missing and {s["keyword"] for s in secs} == {"응시자격", "서류심사", "검정과목", "응시수수료", "일정"}, missing
assert min(len(s["text"]) for s in secs) >= 200 and sum(len(s["text"]) for s in secs) <= server.SECTIONS_TOTAL
print("ok")

# 제목이 없는 보도자료: 제목으로 못 찾으면 그 낱말이 든 문장 줄을 돌려준다 (메뉴 줄은 제외)
PRESS = MENU + "\n□ 제66회 간호사 국가시험은 전체 26,291명의 응시자 중 25,092명이 합격하여 95.4%의 합격률을 기록했다.\n합격률\n"
assert server.find_sections(PRESS, ["합격률"])[1] == ["합격률"]
paras, still = server.find_paragraphs(PRESS, ["합격률", "응시자격", "검정과목"])
assert [p["keyword"] for p in paras] == ["합격률"] and "95.4%" in paras[0]["text"] and paras[0]["match"] == "문단", paras
assert still == ["응시자격", "검정과목"], still  # 메뉴의 짧은 '응시자격' 줄은 문단이 아님

# 공식 판정: 목록·정부 도메인만 공식, 비공식이면 날짜를 비우고 이유를 남긴다
assert server.is_verified_official("www.kuksiwon.or.kr") and server.is_verified_official("www.korea.kr")
assert server.is_verified_official("www.gov.kr") and server.is_verified_official("www.moel.go.kr")
assert not server.is_verified_official("www.ajoumc.or.kr") and not server.is_verified_official("notkorea.kr")
server.UNOFFICIAL_LOG = os.path.join(tempfile.mkdtemp(prefix="fp-unoff-"), "u.jsonl")
ev = [{"start": "2026-09-01", "end": "2026-09-01", "text": "2026. 9. 1."}]
r = server.official_gate({"success": True, "source": "https://www.ajoumc.or.kr/x", "events": list(ev), "total_events": 1,
                          "verified_official": "likely", "rounds": [{"name": "1회"}]})
assert r["official"] is False and r["verified_official"] is False and r["events"] == [] and "rounds" not in r, r
assert "비공식 출처" in r["official_note"] and "1건" in r["events_removed"], r
assert '"removed": 1' in open(server.UNOFFICIAL_LOG).read()
r = server.official_gate({"success": True, "source": "https://www.kuksiwon.or.kr/x", "events": list(ev), "total_events": 1})
assert r["official"] is True and r["events"] == ev and "official_note" not in r, r
assert server.official_gate({"success": False, "message": "x"}) == {"success": False, "message": "x"}
print("sections OK")
