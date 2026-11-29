"""Research only (2026-11-29): KRX daily snapshots for the H2 flow study (pykrx).

Run with the research-only venv (pykrx is not installed in the server venv):
  .venv-research\\Scripts\\python.exe scripts\\research-20261129-fetch-krx.py

Per session date it stores, for every KOSPI/KOSDAQ share:
  ohlcv  : open, high, low, close, volume, trading value, change %
  foreign / institution : net buying value (KRW) of 외국인 / 기관합계
  names  : ticker names (for the SPAC/ETN/preferred filters)
into data/reconciliation-audits/research-20261129/krx/<YYYY-MM-DD>.json
(git-ignored). Program trading per stock is not available from pykrx; see
research-20261129-fetch-kis.py. Failures are recorded, never filled in.
"""
import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/reconciliation-audits/research-20261129/krx'


def _f(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def fetch_day(stock, ymd, pause):
    day = {'date': f'{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}', 'ohlcv': {}, 'foreign': {}, 'institution': {},
           'names': {}, 'errors': []}
    frame = stock.get_market_ohlcv(ymd, market='ALL')
    time.sleep(pause)
    if frame is None or frame.empty:
        return None
    for code, r in frame.iterrows():
        day['ohlcv'][str(code)] = [_f(r.get('시가')), _f(r.get('고가')), _f(r.get('저가')), _f(r.get('종가')),
                                   _f(r.get('거래량')), _f(r.get('거래대금')), _f(r.get('등락률'))]
    for market in ('KOSPI', 'KOSDAQ'):
        for investor, key in (('외국인', 'foreign'), ('기관합계', 'institution')):
            try:
                net = stock.get_market_net_purchases_of_equities(ymd, ymd, market, investor)
            except Exception as exc:
                day['errors'].append(f'{market}/{investor}: {type(exc).__name__}: {str(exc)[:80]}')
                net = None
            time.sleep(pause)
            if net is None or net.empty:
                day['errors'].append(f'{market}/{investor}: empty')
                continue
            for code, r in net.iterrows():
                day[key][str(code)] = _f(r.get('순매수거래대금'))
                if r.get('종목명'):
                    day['names'][str(code)] = str(r.get('종목명'))
    return day


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2023-12-01')
    ap.add_argument('--end', default='2026-11-27')
    ap.add_argument('--pause', type=float, default=0.4)
    ap.add_argument('--probe', action='store_true', help='fetch one date only and print a summary')
    args = ap.parse_args()
    from pykrx import stock

    OUT.mkdir(parents=True, exist_ok=True)
    if args.probe:
        try:
            day = fetch_day(stock, args.end.replace('-', ''), args.pause)
        except Exception as exc:     # KRX without login answers "LOGOUT", not JSON
            print(f'확인 불가: {type(exc).__name__}: {str(exc)[:120]}')
            return 1
        if not day:
            print('확인 불가: 빈 응답')
            return 1
        print(day['date'], 'ohlcv', len(day['ohlcv']), 'foreign', len(day['foreign']),
              'institution', len(day['institution']), 'names', len(day['names']), 'errors', day['errors'])
        return 0
    cur = dt.date.fromisoformat(args.start)
    stop = dt.date.fromisoformat(args.end)
    fails = 0
    while cur <= stop:
        if cur.weekday() < 5:
            path = OUT / f'{cur.isoformat()}.json'
            if not path.exists():
                try:
                    day = fetch_day(stock, cur.strftime('%Y%m%d'), args.pause)
                except Exception as exc:
                    fails += 1
                    print(cur, 'error', type(exc).__name__, str(exc)[:100], flush=True)
                    if fails >= 10:
                        print('확인 불가: 연속 실패 10회, 중단')
                        return 1
                    time.sleep(5)
                    continue
                fails = 0
                if day:          # None on a holiday: nothing written
                    path.write_text(json.dumps(day, ensure_ascii=False), encoding='utf-8')
                    print(day['date'], len(day['ohlcv']), len(day['foreign']), len(day['institution']),
                          day['errors'][:2], flush=True)
        cur += dt.timedelta(days=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
