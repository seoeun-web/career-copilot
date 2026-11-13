# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users
University students preparing for jobs (spec building: certifications, language tests, training courses). Primary user is the owner, who uses it daily; it is also shown in class demos and to a small survey group (3–5 students) who open it themselves.

## Product Purpose
CC (Career Copilot): a career-prep coach agent. Ask once → it answers from official data with sources, records schedules to Notion only after approval, and points out gaps between a target job's requirements and the user's own records. Success: less time spent searching, re-recording and re-checking.

## Positioning
"Tools speak, the LLM quotes": dates, schedules and course data come from fixed-field tool JSON (Q-net, 국시원, 고용24, Naver, Notion); the agent never invents a date or link and says "확인할 수 없습니다" when there is no source.

## Operating Context
Single page `~/index.html` served on localhost:8080, talking to a Dify agent (`/api/chat`, streaming) and local tool servers (notion-records 8788 `/home`, `/reports`; fetch-page 8787; naver-search 8789). Views: AI Assistant (chat), Overview / 오늘의 대시보드 (built daily 07:50 by `tools/home/home.py`), Notion Knowledge, Personalized News, Schedule, Settings. Korean UI.

## Capabilities and Constraints
- Vanilla HTML/CSS/JS in one file; no build step. Existing element IDs, data attributes and JS behavior must be preserved.
- Must work on phones and support dark mode (user requirement).
- Notion writes happen only after explicit user approval, once per response.
- Briefing cards (schedule/news/notion) are AI summaries cached in localStorage; the dashboard is data-only (no LLM).

## Brand Commitments
- Name: CC (Career Copilot), 커리어 코파일럿.
- AI character: a white Devon Rex cat (user's choice).
- Feel reference given by the user: Proton Lumo guest page (airy, friendly). Reference for feel only; no Proton branding or assets.

## Evidence on Hand
MVP deck `~/Downloads/20251885_이서은_CC(Career Copilot)_MVP` (10 pages, real test transcripts). No testimonials, metrics or survey results yet; do not fabricate them.

## Product Principles
1. Official source or nothing: every date/link shown carries its source.
2. Ask before writing: nothing is saved without the user's approval.
3. Show gaps honestly: missing data is stated, not papered over.
4. One question, finished answer: the user should not have to re-search or re-record.

## Accessibility & Inclusion
Phone-width layouts; dark mode; motion must respect prefers-reduced-motion.
