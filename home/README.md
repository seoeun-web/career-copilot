# home — 8080 첫 화면 대시보드 데이터

`home.py` builds what the demo page (`~/index.html`) shows above the chat.
No LLM is called anywhere: it's Notion reads, the local 보관함 DB and
naver-search.

```
home.py interests   # home-interests.service — after schedule-watch (OnSuccess/OnFailure)
home.py build       # home-build.timer — daily 07:50, and POST /home/refresh (≤3/day)
```

Both read the Notion token/DB from `notion-records/.env` (the units use it
as `EnvironmentFile`) and write 0600 files under `tools/data/` (git-ignored).

## 관심 분야 — `data/interests.json`

`{"auto": [...], "pinned": [...], "blocked": [...], "updated_at"}`

- `auto`: keyword frequency over the bot's Notion notes (title + top-level
  block text) and the 일정 DB (제목·구분·메모). Exam names (a static list
  plus every 보관함 exam_name) all count as **자격·어학**; stopwords,
  particles, URLs and number-ish tokens (584회, 2026년) are dropped; a
  keyword needs ≥2 mentions; top 5.
- `pinned` is always included, `blocked` always left out — edit the file by
  hand or with the chips on the page (`POST /home/interests`). The page
  shows pinned first, then auto.

## `data/home.json`

| key | what |
|---|---|
| `generated_at` | KST ISO time; the page says "어제 기준" after 24 h |
| `schedule` | 일정 DB events starting within 30 days (or still running) |
| `suggestions` | ≤3 다음 행동, one per rule below, each with the `prompt` the page puts in the chat box |
| `news` | per interest: naver-search news for "분야", "분야 신기술", "분야 채용 동향", last 7 days, top 5 whose title/summary names the field |
| `trends` | "청년 고용 형태 변화" + "채용 트렌드", top 5 |
| `alerts` | unread 변경 알림 (≤5) and the latest weekly report (`new` within 7 days) |
| `errors` | a section that failed (`schedule`, `notes`, `news:<분야>`, `trends`, …) — the page shows 불러오지 못했습니다 for it |

News is deduped by 언론사링크 across the whole page (an article appears
once). 자격·어학 is searched as "자격증 어학".

다음 행동 rules, in order:

1. 보관함 has a 접수/원서/신청 start within 14 days for an exam not in the 일정 DB → "OO 접수 일정 저장하기"
2. an interest with no related note → "OO 관련 활동 기록 남기기"
3. a 어학 exam in the 일정 DB whose memo has no 목표 → "목표 점수 정하기"
4. no note in the last 30 days (or none) → "최근 활동 정리하기"

Tests: `python3 tests/test_home.py`.
