"""prioritize_events: 진행 중인 기간과, 다가오는 회차의 지난 접수 기간이 잘리지 않는지 (한능검 81회 사례)."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import prioritize_events  # noqa: E402


def ev(row, label, start, end=None):
    return {"row": row, "label": label, "start": start, "end": end or start}


past = [ev(f"제{n}회", lab, f"2026-0{n - 76}-0{i + 1}") for n in (77, 78, 79) for i, lab in enumerate(["원서접수", "취소좌석", "시험일시", "발표"])]
events = past + [
    ev("제81회", "시험일시", "2026-11-28"),
    ev("제81회", "원서접수", "2026-11-03", "2026-11-10"),
    ev("제80회", "원서접수", "2026-09-15", "2026-09-22"),
    ev("제82회", "환불", "2026-11-03", "2026-11-17"),  # 오늘 끝나는 기간
]
shown, total = prioritize_events(events, date(2026, 11, 17), 3)
assert total == len(events)
assert [(e["row"], e["label"]) for e in shown] == [("제81회", "시험일시"), ("제81회", "원서접수"), ("제82회", "환불")], shown

# 회차 정보가 없는 행끼리 묶이지 않는다
loose = [{"label": "a", "start": "2026-01-01", "end": "2026-01-01"}, {"label": "b", "start": "2026-12-01", "end": "2026-12-01"}]
assert [e["label"] for e in prioritize_events(loose, date(2026, 11, 17), 1)[0]] == ["b"]
print("test_prioritize OK")
