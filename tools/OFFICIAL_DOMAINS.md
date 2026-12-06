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

## 2단계 (설계): 공식 도메인을 공공데이터에서 주기적으로 가져오기

| 출처 | 형태 | 키 | 갱신 | 쓸 항목 |
|---|---|---|---|---|
| 한국직업능력연구원_민간자격등록정보 (data.go.kr 15075600, 원천 pqi.or.kr) | CSV 파일 | 없음 (파일 내려받기) | 반기 (6/30·12/31 기준) | `현재상태`, `자격관리기관`, `기관홈페이지`, `공인여부` |
| 한국산업인력공단_국가자격 종목 목록 (data.go.kr 15082998) | CSV 파일 | 없음 | 연간 | `자격구분명`, `계열명`, `종목명` (시행기관 열 **없음**) |
| 큐넷 Open API (종목 목록·종목 정보, 이미 쓰는 키) | REST | 있음 (공공데이터포털 serviceKey) | 수시 | 시행기관·홈페이지 항목 **없음** |

방법
1. 민간자격: CSV를 반기마다 내려받아 `현재상태=등록`인 행의 `기관홈페이지`에서 base domain을 뽑는다.
   블로그·카페·쇼핑몰 주소(blog.naver.com, cafe.*, smartstore 등)와 `config/denylist.txt`는 버린다.
   공인 민간자격(`공인여부=Y`)은 바로 목록 후보, 비공인은 "자격명 ↔ 도메인" 연결만 저장해 3단계 판단 근거로 쓴다.
   결과는 `config/official_registry.json`(도메인, 기관명, 자격명, 출처, 기준일)로 커밋 → PR로 사람이 확인 후 합친다.
2. 국가자격: 시행기관 홈페이지를 주는 API·파일을 찾지 못했다. 국가기술자격과 큐넷 국가전문자격은
   한국산업인력공단(q-net.or.kr) 시행이라 이미 목록에 있다. 그 밖의 국가자격 시행기관(국시원처럼 별도 기관)은
   수가 적어(수십 곳) 사람이 관리하는 표로 두고, 큐넷 종목 상세 페이지의 시행기관 문구와 반기마다 대조만 한다.
3. 필요한 것: 공공데이터포털 파일 내려받기는 키가 필요 없다. 주기 실행은 기존 systemd 타이머 방식(주 1회 확인,
   파일 수정일이 바뀌었을 때만 처리).

## 3단계 (설계): 자주 나오는 비공식 도메인을 후보로 모아 PR

1. 모으기: 주간 점검이 지난 7일의 (a) `unofficial_dates.jsonl`, (b) 점검 질문 답의 도구 기록 중 `공식=false`
   도메인을 센다. 3회 이상 나온 도메인만 후보.
2. 판단 근거 붙이기 (사람이 정하게, 자동 승인은 하지 않는다):
   2단계 registry에 있는지(기관명·자격명), 정부·공공 도메인 형태(`.or.kr`·`.re.kr`)인지, HTTPS 인증서,
   나온 질문의 시험명. 대학·병원·수험정보·블로그로 보이면 "비추천"으로 표시.
3. 올리기: 후보 표를 `official_domains.py`의 `DEFAULT_ALLOW`에 더하는 PR(추천)과 표만 담은 본문으로 만든다.
   지금 `WC_GH_TOKEN`은 Issues 읽기·쓰기만 있고 데이터 PR은 첫 4주 꺼져 있으므로, 그 동안은 같은 내용을
   이슈로 올리고(라벨 `official-candidate`), PR 권한(Contents·Pull requests 쓰기)을 줄 때 PR로 바꾼다.

## 정리가 필요한 기존 기능
`approve_domain.py --auto`(fetch-page-official.service, 매일 schedule-watch 뒤)는 `official_score`(내용 점수)와
성공 일수로 도메인을 승인 목록에 **자동** 넣는다. 승인 목록은 공식 판정에 들어가므로 "내용 점수는 공식 판정에
쓰지 않는다"와 부딪힌다. → (가)로 정함(2026-12-06): schedule-watch 뒤 자동 실행을 끊었다. `approve_domain.py`를 손으로 돌리는 것은 그대로 된다.
현재 승인 목록: gosi.kr(수동), topcit.or.kr(이전 `--auto`가 등록, 그대로 둠).
