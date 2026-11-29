"""Research only (2026-11-29): KIS per-stock program trading / investor flow, read only.

PAPER app key only, the app's cached access token only (no token is issued),
GET on two quotation paths only, through KisApi's shared PAPER gateway lock
(~1 call / 1.1 s, shared with the running PAPER server). Never LIVE.

  --db      a COPY of data/paper/trading.db (opened ?mode=ro)
  --codes   JSON {code: [YYYY-MM-DD, ...]} of candidate-days to cover
            (study.py --emit-candidates writes one)
  --probe   one call (005930, program trading) and a summary, nothing stored

Paths (KIS official samples, examples_llm/domestic_stock):
  종목별 프로그램매매추이(일별) FHPPG04650201
      /uapi/domestic-stock/v1/quotations/program-trade-by-stock-daily
      FID_COND_MRKT_DIV_CODE=J, FID_INPUT_ISCD, FID_INPUT_DATE_1
      -> output[].stck_bsop_date, whol_smtn_ntby_tr_pbmn (순매수 거래대금)
  종목별 투자자매매동향(일별) FHPTJ04160001 (cross-check of the pykrx flows)
      /uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily

Output: data/reconciliation-audits/research-20261129/kis_program.json
"""
import argparse
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/reconciliation-audits/research-20261129'
PROGRAM_PATH = '/uapi/domestic-stock/v1/quotations/program-trade-by-stock-daily'
INVESTOR_PATH = '/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily'
READ_PATHS = {PROGRAM_PATH: 'FHPPG04650201', INVESTOR_PATH: 'FHPTJ04160001'}


class Refused(Exception):
    pass


def _load(name, rel, stub=None):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    if stub is not None:
        module.wiz = stub
    spec.loader.exec_module(module)
    return module


class ReadOnlyConfig:
    """trading_config reader; writes are dropped, never stored."""

    def __init__(self, db, user_id, box):
        self.db, self.user_id, self.box = db, user_id, box
        self.broker_provider, self.order_policy, self.trade_verifier = 'kis', None, None

    def _current_user_id(self):
        return self.user_id

    def get_config(self, key, default=''):
        for storage_key in (f'user:{self.user_id}:{key}', key):
            row = self.db.execute('select value from trading_config where key=?', (storage_key,)).fetchone()
            if row is not None:
                return self.box.decrypt(row[0])
        return default

    def set_config(self, *args, **kwargs):
        return None


def paper_reader(db_path):
    os.environ['TRADING_MODE'] = 'PAPER'      # read before kis_api is loaded
    db = sqlite3.connect(f'file:{Path(db_path).as_posix()}?mode=ro', uri=True)
    users = {m.group(1) for (k,) in db.execute("select key from trading_config where key like 'user:%:kis_paper_app_key'")
             for m in [re.match(r'user:([^:]+):kis_paper_app_key$', k)] if m}
    if len(users) != 1:
        raise Refused(f'PAPER 사용자 수가 1이 아님({len(users)})')
    box = _load('r1129_secret_box', 'src/portal/trading/model/secret_box.py')
    holder = {}
    stub = type('Wiz', (), {'model': lambda self, name: holder['kst'].Model,
                            'logger': lambda self, *a: None})()
    holder['kst'] = _load('r1129_kst', 'src/portal/trading/model/kst.py', stub)
    kis = _load('r1129_kis', 'src/portal/trading/model/struct/kis_api.py', stub)
    if not kis.PAPER_MODE:
        raise Refused('PAPER 모드가 아님')

    class ReadOnlyKis(kis.KisApi):
        def _issue_token(self, *args, **kwargs):
            raise Refused('캐시된 PAPER 토큰이 없거나 만료됨 — 새로 발급하지 않음')

        def _log(self, *args, **kwargs):
            pass

        def _request(self, method, path, tr_id, *args, **kwargs):
            if str(method).upper() != 'GET' or READ_PATHS.get(path) != tr_id:
                raise Refused(f'읽기 외 요청 차단: {method} {path}')
            return super()._request(method, path, tr_id, *args, **kwargs)

    config = ReadOnlyConfig(db, users.pop(), box)
    return ReadOnlyKis(config)


def program_rows(api, code, ymd):
    data = api._request('GET', PROGRAM_PATH, READ_PATHS[PROGRAM_PATH], params={
        'FID_COND_MRKT_DIV_CODE': 'J', 'FID_INPUT_ISCD': code, 'FID_INPUT_DATE_1': ymd}, retries=1) or {}
    if str(data.get('rt_cd', '')) != '0':
        raise RuntimeError(f"{data.get('msg_cd', '')} {str(data.get('msg1', '')).strip()[:80]}")
    return parse_program_rows(data)


def parse_program_rows(data):
    """{YYYY-MM-DD: net program buying value (KRW)} from one reply."""
    out = {}
    rows = data.get('output') or data.get('output2') or data.get('output1') or []
    if isinstance(rows, dict):
        rows = [rows]
    for row in rows:
        day = str(row.get('stck_bsop_date') or '')
        value = row.get('whol_smtn_ntby_tr_pbmn')
        if len(day) == 8 and value not in (None, ''):
            out[f'{day[:4]}-{day[4:6]}-{day[6:]}'] = float(value)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', required=True, help='copy of data/paper/trading.db')
    ap.add_argument('--codes', help='JSON {code: [YYYY-MM-DD, ...]}')
    ap.add_argument('--probe', action='store_true')
    ap.add_argument('--max-calls', type=int, default=3000)
    args = ap.parse_args()
    try:
        api = paper_reader(args.db)
        if not api.has_valid_cached_token(min_ttl_sec=600):
            raise Refused('캐시된 PAPER 토큰이 없거나 10분 안에 만료됨 — 새로 발급하지 않음')
        if args.probe:
            rows = program_rows(api, '005930', time.strftime('%Y%m%d'))
            days = sorted(rows)
            print('program-trade-by-stock-daily 005930:', len(rows), 'rows', days[:1], days[-1:])
            return 0
    except Refused as exc:
        print(f'확인 불가: {exc}')
        return 2
    except Exception as exc:
        print(f'확인 불가: {type(exc).__name__}: {str(exc)[:120]}')
        return 2
    wanted = json.loads(Path(args.codes).read_text(encoding='utf-8'))
    path = OUT / 'kis_program.json'
    store = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    calls = 0
    for code, days in sorted(wanted.items()):
        have = store.setdefault(code, {})
        for day in sorted(days, reverse=True):
            if day in have or calls >= args.max_calls:
                continue
            try:
                got = program_rows(api, code, day.replace('-', ''))
            except Exception as exc:
                print(code, day, 'error', str(exc)[:100], flush=True)
                calls += 1
                continue
            calls += 1
            have.update(got)
            if day not in got:
                have[day] = None       # asked, not served: recorded as missing
        path.write_text(json.dumps(store), encoding='utf-8')
        print(code, len(have), 'days', calls, 'calls', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
