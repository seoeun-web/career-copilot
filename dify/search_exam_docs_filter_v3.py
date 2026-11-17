"""search_exam_docs 워크플로의 '결과 정리' 코드 노드 (v3 지식베이스용).

Dify 코드 노드에 이 파일 내용을 그대로 붙여넣는다. 입력 변수: result(지식 검색 → result), query(시작 → query).
표준 라이브러리만 쓴다.

규칙
- 질문에서 (종목, 회차) 쌍을 뽑는다. 회차는 바로 앞에 나온 종목과 묶고(앞에 없으면 바로 뒤 종목), 긴 종목명을 먼저 찾는다(산업기사 > 기사).
- 쌍이 있으면 종목·회차가 모두 같은 줄만 남긴다. 회차는 있는데 종목을 모르면 "검색 결과 없음"(에이전트가 getExamSchedule로 넘어간다).
- 회차 없이 종목만 있으면 그 종목 줄만 남긴다.
- 질문에 1차/2차/3차/필기/실기/면접 또는 정기/추가/상시가 있으면 구분도 맞춘다.
"""
import re

# v3 파일의 종목 전체 (make_rag_v3.py 출력 기준)
KB_SUBJECTS = [
    "기능사", "기능장", "기사", "기술사", "과정평가형자격", "일학습병행자격", "전문자격(계열 공통)",
    "2026년 WEST 커리어 도전 수기 공모전", "2026 WEST 프로그램 공모전 (※'25년도 선발 참가자 대상)",
]
# 지식베이스에는 없지만 짧은 종목명으로 잘못 읽히면 안 되는 이름 (산업기사 → 기사로 오인 방지)
OTHER_SUBJECTS = ["산업기사"]

# 질문에 쓰일 표기 → 종목. 괄호 설명과 '자격' 꼬리를 뗀 별칭도 받는다.
ALIASES = {}
for _s in KB_SUBJECTS + OTHER_SUBJECTS:
    for _a in {_s, re.sub(r"\s*\(.*?\)\s*$", "", _s), re.sub(r"자격$", "", _s)}:
        if _a:
            ALIASES.setdefault(_a, _s)
_ALIAS_RE = re.compile("|".join(re.escape(a) for a in sorted(ALIASES, key=len, reverse=True)))
_ROUND_RE = re.compile(r"제?\s*(\d+)\s*회(?!사)")  # 80회, 제80회, 80회차 ('회사'는 제외)
_STAGES = ["1차", "2차", "3차", "필기", "실기", "면접"]
_EXAM_WORDS = re.compile(r"시험|접수|일정|발표|자격|공모전|회차")
NO_RESULT = "검색 결과 없음: 지식베이스 문서에 관련 내용이 없습니다."


def _fields(chunk):
    out = {}
    for part in chunk.split("|"):
        k, sep, v = part.partition(":")
        if sep:
            out.setdefault(k.strip(), v.strip())
    return out


def _parse_query(q):
    """(언급된 종목 집합, (종목|None, 회차) 쌍 목록)"""
    tokens = [(m.start(), "subject", ALIASES[m.group(0)]) for m in _ALIAS_RE.finditer(q)]
    tokens += [(m.start(), "round", m.group(1)) for m in _ROUND_RE.finditer(q)]
    tokens.sort()
    subjects, pairs, current = set(), [], None
    for i, (_, kind, value) in enumerate(tokens):
        if kind == "subject":
            current = value
            subjects.add(value)
        else:
            # 앞에 종목이 없으면("제80회 기능장") 바로 뒤 종목과 묶는다
            after = next((v for _, k, v in tokens[i + 1:] if k == "subject"), None)
            pairs.append((current or after, value))
    return subjects, pairs


def _stage_ok(q, kind):
    stages = [s for s in _STAGES if s in q]
    if stages and not any(s in kind for s in stages):
        return False
    if "추가" in q and "추가접수" not in kind:
        return False
    if "상시" in q and "상시" not in kind:
        return False
    if "정기" in q and ("추가접수" in kind or "상시" in kind):
        return False
    return True


def main(result: list, query: str) -> dict:
    q = query or ""
    chunks = [r.get("content", "").strip() for r in result or [] if r.get("content")]
    subjects, pairs = _parse_query(q)

    if pairs:
        if any(s is None or s in OTHER_SUBJECTS for s, _ in pairs):
            return {"text": NO_RESULT}  # 회차는 있는데 종목을 모르거나 지식베이스에 없는 종목
        wanted = set(pairs)
        chunks = [c for c in chunks if (_fields(c).get("종목"), _fields(c).get("회차")) in wanted]
    elif subjects:
        if subjects <= set(OTHER_SUBJECTS):
            return {"text": NO_RESULT}
        chunks = [c for c in chunks if _fields(c).get("종목") in subjects]
    elif not _EXAM_WORDS.search(q):
        return {"text": NO_RESULT}  # 시험 일정과 무관한 질문

    chunks = [c for c in chunks if _stage_ok(q, _fields(c).get("구분", ""))]
    if not chunks:
        return {"text": NO_RESULT}
    return {"text": "\n\n---\n\n".join(chunks)}
