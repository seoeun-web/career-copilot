# Design

Two themes by `prefers-color-scheme`: **light = lavender morning** (below), **dark = code-editor theme**.

## Dark: code-editor theme (2026-11-11)
- Exactly eight colors, each with one meaning (CSS vars `--ed-*`): ground #13111c, panel #1c1929, rule #2e2943, text #efedf8, dim #a29cbc, violet #a996ff (today line · links · selection), green #5fd39a (접수 중), coral #ff9c7a (마감 7일 이내; also errors). Calmer lavender-dark values replaced the first editor palette (#15112E…) on 2026-11-11 because it was hard on the eyes.
- Flat: no rounded cards, shadows or gradients (forced in the dark media block). The one exception is the today line's single soft glow.
- Type: Wanted Sans Variable v1.0.3 (titles 800, body 400, dates tabular-nums); JetBrains Mono 5.1.1 only in the chat input line (`$` prompt).
- Selected items keep body text and show selection with a 1px violet edge (violet on #342C63 is only 3.7:1).
- Motion: only the today line draws in on load; off under reduced motion.

## Layout (both themes)
Overview = 8-week registration timeline (보관함 접수 periods, one row per exam, merged rounds, today line) → two columns of ruled rows (내 목표 시험, 추천 훈련과정, 다음 할 일 | 관심 분야 소식 with 기술/정책/트렌드 tabs, 새 알림) → Notion 기록 요약 one line each. Agent chat is a right-side panel (`#chatPanel`), opened from the nav, the quick-ask bar or "에이전트에게 묻기". Phone: timeline scrolls sideways, everything else stacks.

## Mascot: 코파 (assets/mascot/*.svg, traced from ~/Downloads/마스코트 시트.png)
greet (overview head) · alert (beside the timeline when a 접수 closes within 7 days, with a sentence) · thinking (loading, agent waiting) · sleepy (empty states, with a next-step sentence) · avatar (goggles + eyes; chat and brand). Always `alt="" aria-hidden="true"`; the adjacent text carries the information. Served via server.py's STATIC_FILES allowlist.

World: **lavender morning** — airy lilac light, white paper surfaces, one confident violet, and a white Devon Rex cat who lives in the UI. Feel reference from the user: Proton Lumo guest page (feel only; no Proton branding/assets).

## Tokens (index.html `:root`, dark overrides under `prefers-color-scheme: dark`)
- Ground `--bg` #f7f5fd with two soft radial washes (light mode only; dark is near-flat #13111c).
- Surfaces `--surface` white / #1c1929; lines `--line` #e7e2f6.
- Accent `--accent` #6243d8 (dark #a996ff, ink #15121f). Text #1d1933, secondary #4a4566, muted #6c6789 (all ≥4.5:1).
- Radius 10 / 16 / 22px; buttons and chips are pills. Shadows are offset, soft, violet-tinted in light and black in dark.
- Type: Pretendard Variable; titles 28px/750, -0.03em; body 14.5px (15px on phones); `word-break: keep-all` for Korean.

## The cat
- Inline SVG from `catSvg(cls)` (one copy per instance so blinks desync). Style: soft, outline-free, rounded full-body mascot sitting upright (head-dominant, near-round chubby face), flat fills with one shade tone, faint drop shadow; big glossy dark eyes, pink inner ears and blush. Devon Rex cues: oversized wide-set ears and a curly tuft on the crown.
- States: default (blinks), `lively` (+ rare ear twitch, slow tail sway: brand, page heads, welcome), `thinking` (head tilt + eyes look around; also via `.avatar.thinking`), `droop` (ears down; also on an assistant turn with an error).
- Appears: brand mark, every page head, chat welcome (large), reply avatar, empty / loading / error states.

## Motion
One authored moment: the welcome cat rises out of a blur and the greeting follows. Elsewhere only: turn entrance (8px rise), view switch (6px rise), hover lifts on cards/prompts, press scale on buttons. Ease `cubic-bezier(.16,1,.3,1)`. `prefers-reduced-motion` disables all animation and transitions.

## Refresh 2026-12-08: glass cat (supersedes the flat rules above where they conflict)
- Mascot: one 3D black cat with glass ears/cheeks/legs and a mint tail ring (`assets/mascot/cat-mascot.png`, full body; `cat-head.png` for the brand mark, chat avatar and chat head). States are classes on the same image: thinking sways, sleepy is desaturated, alert tilts.
- Palette from the cat: paper #F7F8F6, ink #17191D (the cat's black; primary buttons, user bubbles, send button), cyan accent #0A7285 (links, focus), mint glow #4FE3C9 (light only), violet #8B7CF6 (thinking pulse only), glass #E6F2F2 (selected states). Status colors unchanged (green 접수 중, coral-red 마감 임박).
- Type: Wanted Sans only; monospace removed. Home question 40px / 750 / -0.045em.
- Shape: pills for buttons, chips, nav; 16px panels; 24px home composer with one soft raised shadow.
- Motion: one spring curve (`--spring`, CSS linear() from stiffness 260 / damping 20) for everything that answers the user: page switch, panel open, new turn, tool step, press (scale .94), hover lift. The only unprompted motion is the cat: hero entrance, float, cursor tilt, status glow (`window.Copa`: idle → listening while typing → thinking on send with cyan/violet pulse → responding with steady mint glow → idle). Tool steps and "생각하는 중…" shimmer while running. `prefers-reduced-motion` turns all of it off.

## Refinement 2026-12-08 (2): calm motion, C.C
- Name is **C.C**, with the full-body cat standing right beside it (34px, breathing only, no glow). The brand links home.
- Cat motion: soft spring (stiffness 90 / damping 19, no overshoot) for following and breathing; the 260/20 spring only for a press and a status change. Breath every 4.6s, ±3px float, head turn ≤7° toward the cursor, and a slow few-degree glance around when the mouse has been still for 4s.
- Page changes: View Transitions cross-fade (old page fades out 0.18s, new one fades in and rises 6px over 0.42s); the header stays put. Panel, messages and tool steps arrive with the same smooth ease, no bounce.
- Hover: a shade darker and about 3–4% bigger over 0.25s; no lifts. Press: 0.96.
