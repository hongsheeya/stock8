"""Research only (2026-11-29): OpenDART disclosure list for the H1 risk filter.

Key: environment variable DART_API_KEY, else the file
%USERPROFILE%\\.stock8\\dart_api_key.txt. Nothing else is read, nothing is
written back, and the key is never printed. Without a key the script reports
"키 대기" and exits with code 2.

Fetch: list.json over 3-month windows (the API limit without corp_code), for
pblntf_ty B (주요사항보고: 유상증자/CB/BW 결정) and I (거래소공시: 거래정지,
관리종목, 불성실공시, 감사의견 거절 ...). Every row whose report name matches a
primary or secondary risk pattern is kept in
data/reconciliation-audits/research-20261129/dart_risk_rows.json (git-ignored).
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import research_20261129_lib as L  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/reconciliation-audits/research-20261129'
LIST_URL = 'https://opendart.fss.or.kr/api/list.json'
KEY_FILE = Path(os.path.expanduser('~')) / '.stock8' / 'dart_api_key.txt'


def read_key():
    key = os.environ.get('DART_API_KEY', '').strip()
    if key:
        return key
    try:
        return KEY_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


class DartStop(Exception):
    pass


def fetch_page(session, key, bgn, end, ty, page, pause):
    params = {'crtfc_key': key, 'bgn_de': bgn, 'end_de': end, 'pblntf_ty': ty,
              'page_no': page, 'page_count': 100, 'sort': 'date', 'sort_mth': 'asc'}
    for attempt in range(4):
        time.sleep(pause)
        try:
            resp = session.get(LIST_URL, params=params, timeout=20)
            data = resp.json()
        except Exception as exc:  # network hiccup: retry, never read as empty
            last = type(exc).__name__
            time.sleep(2 * (attempt + 1))
            continue
        status = str(data.get('status', ''))
        if status == '000':
            return data
        if status == '013':          # no data in this window
            return {'list': [], 'total_page': 0}
        if status in ('010', '011', '012', '020', '021', '901'):
            # bad/unregistered key, IP, or the daily limit: stop, do not retry
            raise DartStop(f'OpenDART status {status}: {str(data.get("message", ""))[:80]}')
        last = f'status {status}'
        time.sleep(2 * (attempt + 1))
    raise DartStop(f'OpenDART 조회 실패({bgn}~{end} {ty} p{page}): {last}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2023-12-01')
    ap.add_argument('--end', default='2026-11-27')
    ap.add_argument('--types', default='B,I')
    ap.add_argument('--pause', type=float, default=0.25, help='seconds between calls')
    args = ap.parse_args()

    key = read_key()
    if not key:
        print('키 대기: DART_API_KEY 환경변수나 %USERPROFILE%\\.stock8\\dart_api_key.txt 가 없습니다. H1 실행 보류.')
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / 'dart_risk_rows.json'
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'done': [], 'rows': []}
    done = set(state['done'])
    session = requests.Session()
    calls = 0
    try:
        for bgn, end in L.quarter_windows(args.start, args.end):
            for ty in args.types.split(','):
                tag = f'{bgn}-{end}-{ty}'
                if tag in done:
                    continue
                page, total_page, kept, seen = 1, 1, 0, 0
                while page <= total_page:
                    data = fetch_page(session, key, bgn, end, ty, page, args.pause)
                    calls += 1
                    total_page = int(data.get('total_page') or 0)
                    for row in data.get('list') or []:
                        seen += 1
                        if str(row.get('stock_code') or '').strip() and L.classify_disclosure(row.get('report_nm'), extra=True):
                            state['rows'].append({k: row.get(k) for k in (
                                'corp_cls', 'corp_name', 'corp_code', 'stock_code', 'report_nm',
                                'rcept_no', 'flr_nm', 'rcept_dt', 'rm')})
                            kept += 1
                    page += 1
                state['done'].append(tag)
                path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
                print(f'{tag}: {seen} rows, {kept} risk rows, {calls} calls so far', flush=True)
    except DartStop as exc:
        path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        print(f'중단: {exc} (진행분 저장, 다시 실행하면 이어서 받음)')
        return 3
    print(f'완료: {len(state["rows"])} risk rows -> {path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
