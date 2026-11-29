"""KS daytrade candidates x disclosures (H1) and order flow (H2).

Pre-registration: research/2026-11/ks/disclosure_flow/PREREG.md
Data (git-ignored, data/reconciliation-audits/research-20261129/):
  krx/<YYYY-MM-DD>.json  scripts/research-20261129-fetch-krx.py (pykrx)
  dart_risk_rows.json    scripts/research-20261129-fetch-dart.py (OpenDART key)
  kis_program.json       scripts/research-20261129-fetch-kis.py (KIS PAPER, cached token)

  python -X utf8 research/2026-11/ks/disclosure_flow/study.py > research/2026-11/ks/disclosure_flow/results.txt
"""
import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'scripts'))
import research_20261129_lib as L  # noqa: E402

DATA = ROOT / 'data/reconciliation-audits/research-20261129'
START, END, SPLIT = '2024-01-02', '2026-11-27', '2025-07-01'
H1_WINDOW, H1_WINDOW_ALT = 5, 20
ALPHA_H2, ALPHA_H1 = 0.05 / 4, 0.05
MIN_N_H2, MIN_N_H1 = 300, 30
HALF_YEARS = ('2024H1', '2024H2', '2025H1', '2025H2', '2026H1', '2026H2')
MIN_ROWS = 1000      # a full KRX day has ~2,700 shares; fewer means a broken snapshot


def load_krx():
    days = {}
    for path in sorted((DATA / 'krx').glob('*.json')):
        j = json.loads(path.read_text(encoding='utf-8'))
        if len(j.get('ohlcv') or {}) > MIN_ROWS:
            days[j['date']] = j
    return days


def candidate_days(krx, program=None):
    """[(D, [row])] for D in the study window; row has the D trade outcomes and
    D-1 features."""
    cal = sorted(krx)
    out, skipped = [], defaultdict(int)
    for i in range(1, len(cal)):
        d, prev = cal[i], cal[i - 1]
        if not START <= d <= END:
            continue
        p, today = krx[prev], krx[d]
        names = p.get('names') or {}
        prev_rows = [{'code': c, 'name': names.get(c, ''), 'close': v[3], 'volume': v[4], 'turnover': v[5],
                      'change': v[6]} for c, v in p['ohlcv'].items()]
        rows = []
        for cand in L.build_universe(prev_rows):
            c = cand['code']
            bar = today['ohlcv'].get(c)
            if not bar:
                skipped['no_bar'] += 1
                continue
            b = dict(zip(('open', 'high', 'low', 'close', 'volume'), bar[:5]))
            r_oc = L.open_close_trade(b)
            if r_oc is None:
                skipped['not_tradable'] += 1
                continue
            fn, inn = p['foreign'].get(c), p['institution'].get(c)
            prog = None
            if program is not None:
                prog = (program.get(c) or {}).get(prev)
            rows.append({'code': c, 'day': d, 'r_oc': r_oc, 'r_br': L.bracket_trade(b),
                         'foreign_net': fn, 'institution_net': inn, 'program_net': prog,
                         'flow_ratio': L.flow_ratio(fn, inn, cand['turnover']) if fn is not None and inn is not None else None})
        out.append((d, rows))
    return cal, out, dict(skipped)


def fmt_stats(s):
    if not s.get('n'):
        return 'n    0'
    return (f"n {s['n']:5d} avg {s['mean']:+.3f}% med {s['median']:+.3f}% win {s['win_rate']:4.1f}% "
            f"p5 {s['p5']:+.2f}% worst {s['worst']:+.2f}%")


def by_day(rows, key='r_oc'):
    out = defaultdict(list)
    for r in rows:
        out[r['day']].append(r[key])
    return out


def section(days_rows, keep_fn, label, cal_days, alpha, test=True):
    """Compare kept rows against all rows of the same candidate-days."""
    all_rows = [r for _, rows in days_rows for r in rows]
    kept = [r for d, rows in days_rows for r in keep_fn(rows)]
    res = {'label': label}
    print(f'\n## {label}')
    for name, part in (('전체', lambda r: True), ('앞 구간', lambda r: r['day'] < SPLIT), ('뒤 구간', lambda r: r['day'] >= SPLIT)):
        a = L.trade_stats([r['r_oc'] for r in all_rows if part(r)])
        k = L.trade_stats([r['r_oc'] for r in kept if part(r)])
        res[name] = (a, k)
        print(f'  {name:5s} 기준  {fmt_stats(a)}')
        print(f'  {name:5s} 변형  {fmt_stats(k)}')
    hy = {}
    for h in HALF_YEARS:
        a = [r['r_oc'] for r in all_rows if L.half_year(r['day']) == h]
        k = [r['r_oc'] for r in kept if L.half_year(r['day']) == h]
        hy[h] = (statistics.fmean(a) if a else None, statistics.fmean(k) if k else None, len(k))
    res['half_years'] = hy
    print('  반기 거래당 평균(기준→변형, 변형 n): ' + ' | '.join(
        f"{h} {a:+.3f}→{k:+.3f} ({n})" if a is not None and k is not None else f'{h} -' for h, (a, k, n) in hy.items()))
    a_br = L.trade_stats([r['r_br'] for r in all_rows])
    k_br = L.trade_stats([r['r_br'] for r in kept])
    res['bracket'] = (a_br, k_br)
    print(f'  보조(브래킷 +2.0/-1.5) 기준 {fmt_stats(a_br)}')
    print(f'  보조(브래킷 +2.0/-1.5) 변형 {fmt_stats(k_br)}')
    tot_a, mdd_a = L.portfolio_mdd(by_day(all_rows), cal_days)
    tot_k, mdd_k = L.portfolio_mdd(by_day(kept), cal_days)
    res['mdd'] = (mdd_a, mdd_k)
    print(f'  일별 동일가중 포트폴리오: 기준 누적 {tot_a:+.1f}% MDD {mdd_a:.1f}% | 변형 누적 {tot_k:+.1f}% MDD {mdd_k:.1f}%')
    per_day = [len(keep_fn(rows)) for _, rows in days_rows]
    base_day = [len(rows) for _, rows in days_rows]
    print(f'  하루 후보 수 평균: 기준 {statistics.fmean(base_day):.1f}, 변형 {statistics.fmean(per_day):.1f}; '
          f'변형 후보 0개인 날 {sum(1 for n in per_day if n == 0)}/{len(per_day)}')
    res['p'] = None
    if test:
        p = L.stratified_subset_pvalue(by_day(all_rows), by_day(kept))
        res['p'] = p
        print(f'  일 단위 층화 무작위 부분집합 p = {p:.4f} (기준 {alpha:.4f})' if p is not None else '  p = n/a')
    return res


def judge_h2(res, min_n, alpha):
    a_all, k_all = res['전체']
    a_1, k_1 = res['앞 구간']
    a_2, k_2 = res['뒤 구간']
    checks = []
    checks.append(('1 앞·뒤 구간 거래당 평균 > 기준',
                   bool(k_1.get('n') and k_2.get('n') and k_1['mean'] > a_1['mean'] and k_2['mean'] > a_2['mean'])))
    checks.append((f'2 p < {alpha:.4f}', res['p'] is not None and res['p'] < alpha))
    checks.append((f'3 앞·뒤 구간 표본 >= {min_n}', k_1.get('n', 0) >= min_n and k_2.get('n', 0) >= min_n))
    checks.append(('4 하위 5% 분위 기준 대비 -0.10%p 이내',
                   bool(k_all.get('n') and k_all['p5'] >= a_all['p5'] - 0.10)))
    better = sum(1 for a, k, _ in res['half_years'].values() if a is not None and k is not None and k > a)
    checks.append((f'5 반기 4개 이상 개선 ({better}/6)', better >= 4))
    a_br, k_br = res['bracket']
    checks.append(('6 보조(브래킷) 거래당 평균 > 기준', bool(k_br.get('n') and k_br['mean'] > a_br['mean'])))
    return checks


def judge_h1(res, min_n, alpha, removed):
    """Checks 2-5; check 1 (sample) decides 보류 instead of 기각."""
    a_1, k_1 = res['앞 구간']
    a_2, k_2 = res['뒤 구간']
    r1, r2 = removed['앞 구간'], removed['뒤 구간']
    checks = []
    enough = r1.get('n', 0) >= min_n and r2.get('n', 0) >= min_n
    checks.append((f'1 제외 표본 앞·뒤 각 >= {min_n} ({r1.get("n", 0)}/{r2.get("n", 0)}; 미달이면 보류)', enough))
    checks.append(('2 제외 집합 평균 < 남는 집합 평균 (앞·뒤)',
                   bool(r1.get('n') and r2.get('n') and r1['mean'] < k_1['mean'] and r2['mean'] < k_2['mean'])))
    checks.append(('3 필터 후 평균·하위 5%가 기준 이상 (앞·뒤)',
                   bool(k_1.get('n') and k_2.get('n') and k_1['mean'] >= a_1['mean'] and k_2['mean'] >= a_2['mean']
                        and k_1['p5'] >= a_1['p5'] and k_2['p5'] >= a_2['p5'])))
    checks.append((f'4 제외 집합 p < {alpha}', res['p'] is not None and res['p'] < alpha))
    checks.append(('5 포트폴리오 MDD 기준 이상', res['mdd'][1] >= res['mdd'][0]))
    return checks


def print_checks(checks, pending_if_first_fails=False):
    for name, ok in checks:
        print(f'    [{"O" if ok else "X"}] {name}')
    if pending_if_first_fails and not checks[0][1]:
        verdict = '보류(표본 부족)'
    else:
        verdict = '채택(PAPER 섀도 후보)' if all(ok for _, ok in checks) else '기각'
    print(f'  판정: {verdict}')
    return verdict


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--emit-candidates', help='write {code: [D-1 dates]} for the KIS program fetch')
    args = ap.parse_args()
    krx = load_krx() if (DATA / 'krx').exists() else {}
    if not krx:
        dart_ready = (DATA / 'dart_risk_rows.json').exists()
        print('# 국장 단타 후보 x 공시(H1)·수급(H2) — 결과 (사전 등록: PREREG.md)')
        print('KRX 일별 스냅샷 없음 (scripts/research-20261129-fetch-krx.py, KRX 로그인 필요): '
              '후보-일과 거래 결과를 만들 수 없음')
        print('  H2 V1·V2·V4: 보류(데이터 대기: KRX 투자자별 순매수)')
        print('  H2 V3: 보류(데이터 대기: 종목별 프로그램매매, KIS PAPER 캐시 토큰)')
        print('  H1: 보류(' + ('KRX 데이터 대기' if dart_ready else '키 대기: OpenDART, 그리고 KRX 데이터 대기') + ')')
        print('  체결강도·VI: 과거 데이터 없음 → 판정 제외')
        return 0
    program_path = DATA / 'kis_program.json'
    program = json.loads(program_path.read_text(encoding='utf-8')) if program_path.exists() else None
    cal, days_rows, skipped = candidate_days(krx, program)
    cal_days = [d for d, _ in days_rows]
    if args.emit_candidates:
        want = defaultdict(set)
        prev_of = {cal[i]: cal[i - 1] for i in range(1, len(cal))}
        for d, rows in days_rows:
            for r in rows:
                want[r['code']].add(prev_of[d])
        Path(args.emit_candidates).write_text(json.dumps({k: sorted(v) for k, v in want.items()}), encoding='utf-8')
        print('wrote', args.emit_candidates, len(want), 'codes')
        return 0

    n_rows = sum(len(rows) for _, rows in days_rows)
    missing_flow = sum(1 for _, rows in days_rows for r in rows if r['flow_ratio'] is None)
    print('# 국장 단타 후보 x 공시(H1)·수급(H2) — 결과 (사전 등록: PREREG.md)')
    print(f'KRX 스냅샷 {len(cal)}일 {cal[0]}~{cal[-1]}; 판정 구간 D {cal_days[0]}~{cal_days[-1]} ({len(cal_days)}일)')
    print(f'후보-일 {n_rows}건 (하루 평균 {n_rows / len(cal_days):.1f}); 제외: {skipped}; 수급 결측 {missing_flow}건')

    print('\n# H2 수급 (주 결과: 시가 매수 → 종가 매도, 편도 0.10% + 반 틱, 매도세 0.18%)')
    verdicts = {}
    flow_rows = [(d, [r for r in rows if r['flow_ratio'] is not None]) for d, rows in days_rows]
    for variant in L.VARIANTS:
        if variant == 'V3_program_buy':
            have = [(d, [r for r in rows if r['program_net'] is not None]) for d, rows in days_rows]
            n_have = sum(len(rows) for _, rows in have)
            if n_have == 0:
                print(f'\n## {variant}\n  보류(데이터 대기): 종목별 프로그램매매 과거 데이터 없음 '
                      '(pykrx 미지원, KIS PAPER 캐시 토큰 만료로 조회 안 함)')
                verdicts[variant] = '보류'
                continue
            base = have
        else:
            base = flow_rows
        res = section(base, lambda rows, v=variant: L.variant_keep(v, rows), variant, cal_days, ALPHA_H2)
        verdicts[variant] = print_checks(judge_h2(res, MIN_N_H2, ALPHA_H2))
    print('\n## 체결강도·VI: 과거 일별 데이터 없음 → 판정 제외')

    print('\n# H1 위험 공시 필터')
    dart_path = DATA / 'dart_risk_rows.json'
    if not dart_path.exists():
        print('  보류(키 대기): OpenDART 키가 없어 공시 목록을 받지 않음')
        verdicts['H1'] = '보류'
    else:
        dart = json.loads(dart_path.read_text(encoding='utf-8'))
        index = {d: i for i, d in enumerate(cal)}
        for window, extra, primary in ((H1_WINDOW, False, True), (H1_WINDOW_ALT, False, False), (H1_WINDOW, True, False)):
            events = L.risk_events(dart['rows'], extra=extra)
            flag = {}
            for d, rows in days_rows:
                for r in rows:
                    flag[(r['code'], d)] = L.flagged_by_disclosure(events, r['code'], cal, index[d], window)
            label = f'H1 창 {window}거래일' + (' + 확장 목록' if extra else '') + ('' if primary else ' (보조, 판정 외)')
            keep = lambda rows: [r for r in rows if not flag[(r['code'], r['day'])]]  # noqa: E731
            removed_fn = lambda rows: [r for r in rows if flag[(r['code'], r['day'])]]  # noqa: E731
            res = section(days_rows, keep, label + ' — 필터 후', cal_days, ALPHA_H1, test=False)
            removed = {}
            rem_rows = [r for _, rows in days_rows for r in removed_fn(rows)]
            for name, part in (('전체', lambda r: True), ('앞 구간', lambda r: r['day'] < SPLIT), ('뒤 구간', lambda r: r['day'] >= SPLIT)):
                removed[name] = L.trade_stats([r['r_oc'] for r in rem_rows if part(r)])
                print(f'  {name:5s} 제외 집합 {fmt_stats(removed[name])}')
            p_rem = L.stratified_subset_pvalue(by_day([r for _, rows in days_rows for r in rows]), by_day(rem_rows), lower=True)
            print(f'  제외 집합 층화 무작위 p(낮을 확률) = {p_rem:.4f}' if p_rem is not None else '  제외 집합 p = n/a')
            res['p'] = p_rem
            if primary:
                verdicts['H1'] = print_checks(judge_h1(res, MIN_N_H1, ALPHA_H1, removed), pending_if_first_fails=True)
    print('\n# 요약: ' + ', '.join(f'{k} {v}' for k, v in verdicts.items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
