# 국장 단타 후보 × 공시·수급 — 결과 (2026-11-29)

사전 등록: 커밋 `e3f6701` (`PREREG.md`). 판정 기준, 변형, 기간, 비용은 바꾸지 않았다.
원문 출력은 `results.txt`에 있다.

## 판정
| 가설 | 판정 | 근거 |
|---|---|---|
| H1 위험 공시 필터 (5거래일 창) | **보류(키·데이터 대기)** | OpenDART 키 없음. 후보-일과 거래 결과를 만들 KRX 일봉도 로그인 대기 |
| H2 V1 외국인·기관 동반 순매수 | **보류(데이터 대기)** | KRX 정보데이터시스템이 비로그인 요청에 `LOGOUT`(HTTP 400). pykrx 1.2.10은 `KRX_ID`/`KRX_PW` 필수 |
| H2 V2 외국인+기관 합산 순매수 | **보류(데이터 대기)** | 같음 |
| H2 V3 프로그램 순매수 | **보류(데이터 대기)** | pykrx에 종목별 프로그램매매 없음. KIS PAPER 캐시 토큰 11/29 17:30 만료, 새 발급 금지 규칙으로 조회 안 함 |
| H2 V4 수급 비율 상위 절반 | **보류(데이터 대기)** | V1과 같음 |
| 체결강도·VI | 판정 제외 | 과거 일별 값을 구할 곳이 없음 (KIS는 당일·최근 체결만) |

판정에 쓸 숫자가 하나도 나오지 않았다. **채택된 것이 없으므로 실거래 반영 제안도 없다.**
11/27의 "학습·검증을 통과한 후보 없음"은 이 연구로 답하지 못했다. 사전 등록에 적은 대로, 필터(V1~V3, H1)는 후보를 줄이기만 하므로 통과 후보 수를 늘리지 못한다. 순서를 바꾸는 V4도 품질 검사 통과 여부는 바꾸지 않는다.

## 데이터 확보 시도 (모두 11/29 일요일 밤)
1. **기존 1년 분봉 데이터셋** — 엔진 주석의 "2025-10-16..2026-10-20, 613 trades"는 `backfill_ks_minute_archive`가 받은 방향 ETF 7종(`_KS_ARCHIVE_SYMBOLS`)이고, 예전 서버의 `data/live/.../ks_minute_archive`에 있었다. 이 PC에는 없다. 이 PC의 `data/paper/daytrade/ks_minute_archive`는 11-09부터 13일치, 같은 ETF 7종이다. ETF에는 종목 공시·수급 필터가 맞지 않아 쓰지 않았다.
2. **KRX(pykrx)** — 연구 전용 가상환경 `.venv-research`에 pykrx 1.2.10을 설치했다(서버 `.venv`는 건드리지 않음). KRX 정보데이터시스템 전 종목 시세(`MDCSTAT01501`)를 직접 요청하면 `LOGOUT`/HTTP 400이 온다. pykrx 문서는 KRX 회원 로그인(`KRX_ID`, `KRX_PW`)을 필수로 적고 있다. 계정 정보는 사용자 것이므로 넣지 않았다. → **확인 불가(로그인 필요)**
3. **KIS** — 공식 샘플(`koreainvestment/open-trading-api`, `examples_llm/domestic_stock`)에서 TR을 확인했다.
   - 종목별 투자자매매동향(일별) `FHPTJ04160001`, `/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily` (`FID_INPUT_DATE_1` 지정, 연속조회)
   - 종목별 프로그램매매추이(일별) `FHPPG04650201`, `/uapi/domestic-stock/v1/quotations/program-trade-by-stock-daily` (`whol_smtn_ntby_tr_pbmn` = 순매수 거래대금)
   - 주식현재가 투자자 `FHKST01010900` (최근 30일만, 과거 검증에는 부족)
   - PAPER DB 복사본(읽기 전용)의 캐시 토큰은 11/29 17:30에 만료됐다. 새로 발급하지 않았고, 요청은 한 건도 보내지 않았다. 모의 도메인이 위 두 TR을 지원하는지도 아직 모른다. (PAPER 계좌는 11/16~11/26 사용 불가였으나, 11/26 모의투자 재신청·Open API 연동 후 연결 테스트를 통과했고 11/26~27 국내 단타가 정상 체결됐다. 조회 가능성은 계좌가 아니라 TR 지원 여부에 달렸다.) → **확인 불가(토큰 만료)**
4. **OpenDART** — 키 없음. `DART_API_KEY`와 `%USERPROFILE%\.stock8\dart_api_key.txt` 모두 없다. → **키 대기**
5. **체결강도·VI** — 과거 일별 데이터 출처 없음. 판정 제외(사전 등록대로).

## 만든 것
- `scripts/research_20261129_lib.py`: 엔진 후보 규칙 복제(`build_universe`), 틱·비용, 시가→종가와 브래킷 결과, 위험 공시 분류·창, 변형 V1~V4, 층화 무작위 검정, 반기·포트폴리오 통계
- `scripts/research-20261129-fetch-krx.py`: pykrx로 날짜별 전 종목 일봉과 외국인·기관합계 순매수 거래대금 저장 (`--probe`로 하루만 점검)
- `scripts/research-20261129-fetch-dart.py`: 키는 환경변수나 파일에서만 읽고 출력하지 않음. 3개월 창, 공시유형 B·I, 이어받기, 하루 한도(020)에서 멈춤
- `scripts/research-20261129-fetch-kis.py`: PAPER 앱키·캐시 토큰만, 두 조회 경로의 GET만 허용, KisApi의 PAPER 공용 호출 잠금(약 1.1초에 1건) 사용, LIVE 불가
- `research/2026-11/ks/disclosure_flow/study.py`: 사전 등록 기준 그대로 판정 출력. 데이터가 없으면 보류 사유만 출력
- `tests/test_research_20261129_disclosure_flow.py`: 오프라인 테스트 19개 (합성 데이터 종단 실행 포함, 네트워크 없음). 작업 트리 전체 테스트 1,235개 통과
- `.gitignore`에 `.venv-research/` 추가 (연구 전용 가상환경은 커밋하지 않음)

## 계획에서 벗어난 점
- 없음. 데이터가 없어 판정을 실행하지 못했을 뿐, 기준·변형·기간·비용은 그대로다.

## 계획 밖 점검
- 합성 데이터로 `study.py` 전체 경로가 돈다는 것만 확인했다. 합성 숫자는 판정 근거가 아니다.

## 다시 돌리는 법 (데이터가 생기면)
```
# 1) KRX: 사용자가 자기 셸에서 KRX 회원 계정을 환경변수로 설정한 뒤
C:\Users\giguk\stock8-wt-research\.venv-research\Scripts\python.exe -X utf8 scripts\research-20261129-fetch-krx.py --probe
C:\Users\giguk\stock8-wt-research\.venv-research\Scripts\python.exe -X utf8 scripts\research-20261129-fetch-krx.py
# 2) DART: 키 파일을 둔 뒤
C:\Users\giguk\stock8\.venv\Scripts\python.exe -X utf8 scripts\research-20261129-fetch-dart.py
# 3) KIS(선택, V3): 평일 PAPER 서버가 토큰을 새로 받은 뒤, PAPER DB를 임시 폴더에 복사해서
C:\Users\giguk\stock8\.venv\Scripts\python.exe -X utf8 scripts\research-20261129-fetch-kis.py --db <복사본> --probe
C:\Users\giguk\stock8\.venv\Scripts\python.exe -X utf8 research\2026-11\ks\disclosure_flow\study.py --emit-candidates <codes.json>
C:\Users\giguk\stock8\.venv\Scripts\python.exe -X utf8 scripts\research-20261129-fetch-kis.py --db <복사본> --codes <codes.json>
# 4) 판정
C:\Users\giguk\stock8\.venv\Scripts\python.exe -X utf8 research\2026-11\ks\disclosure_flow\study.py > research\2026-11\ks\disclosure_flow\results.txt
```
그 뒤 이 문서를 새 커밋으로 갱신하고 `e3f6701`을 인용한다. 기준은 바꾸지 않는다.

예상 호출량: KRX 약 750거래일 × 5회(시세 1 + 순매수 4) ≈ 3,700회, DART 약 12개 창 × 2유형 × 페이지 수(하루 한도 20,000회 안), KIS 프로그램매매는 후보 종목·날짜 수에 따라 수천 회(초당 1건 이하라 몇 시간).

## 한계
- 일봉 대리 검증이다. vrev·volume_breakout의 분봉 진입·청산을 재현하지 않는다.
- 후보는 D-1 종가 기준 KIS 순위 재구성이다. 장중 순위와 다를 수 있다.
- 품질 검사 통과 후보 수(11/27 문제)는 이 방법으로 잴 수 없다. 재려면 개별 종목 5분봉 1년치로 `auto_train`을 날짜별 재생하고, 수급 조건을 학습 세션에 넣는 별도 연구가 필요하다.
