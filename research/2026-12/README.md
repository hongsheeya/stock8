# 2026-12 전략 검증·점검 모음

실거래·모의 기록과 KIS 1분봉 보관본으로 한 점검입니다. 시세·거래 데이터(`data/`)는 넣지 않았습니다.

| 폴더 | 내용 | 반영된 결정 |
|---|---|---|
| `ks/exit_postmortem/` | 국내 단타 청산 사후분석 (LIVE·PAPER, 11-09 ~ 12-02, 청산 50건). 실행: `scripts/audit-daytrade-exit-postmortem-readonly.py` | 없음 (점검). 대체 스냅숏 가짜 VWAP 청산 3건 재현, 그 밖의 가짜 청산·너무 이른 청산 없음 |
