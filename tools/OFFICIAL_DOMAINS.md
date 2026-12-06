# 공식 출처 판정 (official_domains.py)

공식 = 정부 도메인 규칙(`.go.kr`·`korea.kr`·`gov.kr`와 그 하위) **또는** 공식 목록
(시작 목록 `DEFAULT_ALLOW` + `ALLOWED_DOMAINS` 환경변수 + 승인된 공식 후보).
페이지 내용 점수(`official_score`, `"likely"`)는 응답의 공식 판정에 쓰지 않는다
(fetch_page 안에서 탐색·학습 경로 판단에만 쓴다).

- fetch_page: 응답 출구 `official_gate`가 `official`을 정한다. 비공식이면 `official_note`를 붙이고
  `events`·`rounds`를 비우고(`events_removed`) `data/unofficial_dates.jsonl`에 남긴다.
- naver_search: 결과마다 `공식` true/false, 비공식이 섞이면 `공식_안내`.
- 주간 점검(검수자 보고)이 `unofficial_dates.jsonl`의 최근 7일을 도메인별로 센다.
- web_search_global(naver-search 서버 `/search/global`, Tavily): 해외 기관 시험용. 결과마다 같은 기준으로 `공식`.
  Dify의 ddgo_search·google_search·tavily_search 플러그인은 빼고 이 도구로 바꾼다(키: naver-search `.env`의 `TAVILY_API_KEY`).

## 해외 시험 기관 (2026-12-06)
aws.amazon.com, cloud.google.com, learn.microsoft.com, pmi.org, cfainstitute.org, ets.org, ielts.org, ielts.idp.com, ieltskorea.org(IDP 한국), comptia.org, isc2.org, isaca.org. pearsonvue.com(접수 대행)은 넣지 않음. British Council IELTS 주소는 확인하지 못해 보류.

## 1단계 (적용됨)
정부 도메인 규칙을 코드로, 시작 목록에 국시원·한국산업인력공단·한국청소년활동진흥원·금융투자협회 추가.

## 2단계 (구현, 활용신청 승인 대기): 국가공인 민간자격 관리기관 도메인 자동 반영
- `official_registry.py`: 한국직업능력연구원_민간자격등록정보(data.go.kr 15075600, odcloud, 키 `DATA_GO_KR_SERVICE_KEY`)의
  가장 최신 데이터셋을 가져와 **공인여부=공인 + 현재상태=유효**인 자격의 `기관홈페이지` 도메인만 `data/official_registry.json`의 `auto`에 넣는다.
  `official_domains.allowed_domains()`가 이 목록을 읽는다(파일이 바뀌면 다시 읽음).
- 공인 아닌 등록 민간자격의 도메인은 `candidates`에만 둔다(3단계 판단 근거).
- 누구나 하위 페이지를 만들 수 있는 도메인(`OPEN_HOSTS`: naver.com·google.com·blogspot.com 등)은 넣지 않고 `skipped_open_hosts`에 남긴다.
- 반영할 때마다 추가·제외 도메인을 `data/official_registry_log.jsonl`에 남긴다. 결과가 0개면 기존 목록을 지우지 않고 멈춘다.
- 주 1회: `systemd/official-registry.timer` (월 06:30). 승인 뒤 실제 응답으로 칸 이름을 확인하고 켠다.
- 큐넷 API·국가자격 종목 목록 CSV에는 시행기관 홈페이지 칸이 없어 쓰지 않는다(큐넷 국가자격은 q-net.or.kr로 이미 공식).

## 3단계 (구현): 자주 나오는 비공식 도메인을 이슈로
- fetch_page(비공식 판정), naver_search(kind=web), web_search_global의 `공식=false` 도메인을 `data/unofficial_hosts.jsonl`에 남긴다.
- 주간 점검(검수자)이 최근 7일을 세어, 공식 목록에 없고 3회 이상 나온 도메인을 출처(도구별 횟수)와 민간자격 명단 정보와 함께
  이슈로 올린다(라벨 `official-candidate`, 주마다 한 이슈). 자동 반영은 하지 않고, 사람이 `DEFAULT_ALLOW` PR로 넣는다.

## 정리가 필요한 기존 기능
`approve_domain.py --auto`(fetch-page-official.service, 매일 schedule-watch 뒤)는 `official_score`(내용 점수)와
성공 일수로 도메인을 승인 목록에 **자동** 넣는다. 승인 목록은 공식 판정에 들어가므로 "내용 점수는 공식 판정에
쓰지 않는다"와 부딪힌다. → (가)로 정함(2026-12-06): schedule-watch 뒤 자동 실행을 끊었다. `approve_domain.py`를 손으로 돌리는 것은 그대로 된다.
현재 승인 목록: gosi.kr(수동), topcit.or.kr(이전 `--auto`가 등록, 그대로 둠).
