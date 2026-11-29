"""Offline tests for the 2026-11-29 KS disclosure/flow study helpers (no network)."""
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import research_20261129_lib as L  # noqa: E402


def _load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(code, name='종목', close=10_000, volume=1_000_000, turnover=10e9, change=0.0):
    return {'code': code, 'name': name, 'close': close, 'volume': volume, 'turnover': turnover, 'change': change}


class CostTests(unittest.TestCase):
    def test_tick_size_table(self):
        self.assertEqual(L.tick_size(1_999), 1)
        self.assertEqual(L.tick_size(2_000), 5)
        self.assertEqual(L.tick_size(19_990), 10)
        self.assertEqual(L.tick_size(20_000), 50)
        self.assertEqual(L.tick_size(199_900), 100)
        self.assertEqual(L.tick_size(200_000), 500)
        self.assertEqual(L.tick_size(500_000), 1_000)

    def test_flat_round_trip_costs_side_cost_half_tick_and_tax(self):
        paid = 10_000 * 1.001 + 5
        received = (10_000 * 0.999 - 5) * (1 - 0.0018)
        self.assertAlmostEqual(L.net_return_pct(10_000, 10_000), (received / paid - 1) * 100)
        self.assertLess(L.net_return_pct(10_000, 10_000), -0.47)

    def test_untradable_day_is_none(self):
        self.assertIsNone(L.open_close_trade({'open': 0, 'high': 0, 'low': 0, 'close': 9_000, 'volume': 0}))
        self.assertIsNone(L.bracket_trade({'open': 9_000, 'high': 9_000, 'low': 9_000, 'close': 9_000, 'volume': 0}))

    def test_bracket_takes_stop_first_when_both_levels_trade(self):
        both = {'open': 10_000, 'high': 10_300, 'low': 9_800, 'close': 10_250, 'volume': 1}
        self.assertAlmostEqual(L.bracket_trade(both), L.net_return_pct(10_000, 9_850))
        tp = {'open': 10_000, 'high': 10_300, 'low': 9_900, 'close': 9_950, 'volume': 1}
        self.assertAlmostEqual(L.bracket_trade(tp), L.net_return_pct(10_000, 10_200))
        neither = {'open': 10_000, 'high': 10_100, 'low': 9_900, 'close': 10_050, 'volume': 1}
        self.assertAlmostEqual(L.bracket_trade(neither), L.net_return_pct(10_000, 10_050))


class UniverseTests(unittest.TestCase):
    def test_filters_match_engine_discovery(self):
        rows = [
            _row('000010', turnover=50e9),
            _row('000020', name='에이스팩', turnover=60e9),        # SPAC
            _row('000025', turnover=70e9),                          # preferred share code
            _row('00003A', turnover=80e9),                          # non-numeric code
            _row('000040', close=900, turnover=90e9),               # below min price
            _row('000050', volume=200_000, turnover=95e9),          # below min volume
            _row('000060', turnover=2e9, change=10.0),              # below min turnover
            _row('000070', turnover=4e9, change=29.0),              # >= 28.5%: watch only
            _row('000080', turnover=4e9, change=5.0),
        ]
        codes = [c['code'] for c in L.build_universe(rows)]
        self.assertEqual(set(codes), {'000010', '000080'})

    def test_score_order_and_keep_limit(self):
        rows = [_row(f'{i:05d}0', turnover=(100 - i) * 1e9, change=0.5) for i in range(40)]
        rows.append(_row('999990', turnover=3.5e9, change=12.0))
        out = L.build_universe(rows, keep=20)
        self.assertEqual(len(out), 20)
        # gainer #1 (31*1.7 + 12 = 64.7) outranks trading value #1 (35*1.4 = 49)
        self.assertEqual([c['code'] for c in out[:2]], ['999990', '000000'])
        self.assertEqual(out[0]['momentum_rank'], 1)
        self.assertEqual(out[0]['liquidity_rank'], 999)     # 3.5e9 is outside the top 30 by value
        self.assertAlmostEqual(out[0]['universe_score'], 31 * 1.7 + 12.0)
        self.assertEqual(len(L.build_universe(rows, keep=40)), 31)


class DisclosureTests(unittest.TestCase):
    def test_primary_categories(self):
        cases = {
            '주요사항보고서(유상증자결정)': 'paid_in_capital_increase',
            '[기재정정]주요사항보고서(전환사채권발행결정)': 'convertible_bond',
            '주요사항보고서(신주인수권부사채권발행결정)': 'bond_with_warrant',
            '주권매매거래정지': 'trading_halt',
            '주권매매거래정지해제': 'trading_halt',
            '관리종목지정(감사의견거절)': 'administrative_issue',
            '불성실공시법인지정예고': 'unfaithful_disclosure',
            '감사의견거절': 'audit_opinion_denied',
            '관리종목지정해제': '',
            '불성실공시법인지정취소': '',
            '감사보고서제출': '',
            '주요사항보고서(자기주식취득결정)': '',
            '상장적격성실질심사사유발생': '',
        }
        for name, expected in cases.items():
            self.assertEqual(L.classify_disclosure(name), expected, name)
        self.assertEqual(L.classify_disclosure('상장적격성실질심사사유발생', extra=True), 'listing_review')

    def test_window_excludes_same_day_and_older_than_n_sessions(self):
        cal = ['2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27']
        rows = [{'stock_code': '000010', 'rcept_dt': '20261122', 'report_nm': '주요사항보고서(유상증자결정)'},
                {'stock_code': '000020', 'rcept_dt': '20261127', 'report_nm': '주권매매거래정지'},
                {'stock_code': '000030', 'rcept_dt': '20261120', 'report_nm': '감사의견거절'},
                {'stock_code': '', 'rcept_dt': '20261126', 'report_nm': '감사의견거절'}]
        events = L.risk_events(rows)
        self.assertEqual(set(events), {'000010', '000020', '000030'})
        i = cal.index('2026-11-27')
        self.assertTrue(L.flagged_by_disclosure(events, '000010', cal, i, 4))   # weekend filing inside window
        self.assertFalse(L.flagged_by_disclosure(events, '000020', cal, i, 4))  # same-day filing: no time info
        self.assertFalse(L.flagged_by_disclosure(events, '000030', cal, i, 4))  # older than 4 sessions
        self.assertTrue(L.flagged_by_disclosure(events, '000030', cal, i, 5))
        self.assertIsNone(L.flagged_by_disclosure(events, '000030', cal, i, 6))

    def test_quarter_windows_cover_range_without_gaps(self):
        wins = L.quarter_windows('2023-12-01', '2024-07-15')
        self.assertEqual(wins[0], ('20231201', '20240229'))
        self.assertEqual(wins[-1][1], '20240715')
        import datetime as dt
        day = lambda s: dt.date(int(s[:4]), int(s[4:6]), int(s[6:]))  # noqa: E731
        for (_, e), (b, _) in zip(wins, wins[1:]):
            self.assertEqual(day(b) - day(e), dt.timedelta(days=1))
        for b, e in wins:
            self.assertLessEqual((day(e) - day(b)).days, 92)


class FlowVariantTests(unittest.TestCase):
    rows = [
        {'code': 'a', 'foreign_net': 5, 'institution_net': 3, 'program_net': None, 'flow_ratio': 0.4},
        {'code': 'b', 'foreign_net': 5, 'institution_net': -9, 'program_net': 1, 'flow_ratio': -0.2},
        {'code': 'c', 'foreign_net': -1, 'institution_net': 4, 'program_net': -1, 'flow_ratio': 0.1},
        {'code': 'd', 'foreign_net': None, 'institution_net': None, 'program_net': 2, 'flow_ratio': None},
    ]

    def test_variants(self):
        keep = lambda v: [r['code'] for r in L.variant_keep(v, self.rows)]  # noqa: E731
        self.assertEqual(keep('V1_both_buy'), ['a'])
        self.assertEqual(keep('V2_sum_buy'), ['a', 'c'])
        self.assertEqual(keep('V3_program_buy'), ['b', 'd'])
        self.assertEqual(keep('V4_flow_rank_top_half'), ['a', 'c'])

    def test_flow_ratio(self):
        self.assertAlmostEqual(L.flow_ratio(2e9, -1e9, 10e9), 0.1)
        self.assertIsNone(L.flow_ratio(1, 1, 0))


class StatsTests(unittest.TestCase):
    def test_subset_pvalue_small_for_best_picks_and_large_for_worst(self):
        all_days = {f'd{i}': [float(x) for x in range(10)] for i in range(30)}
        best = {d: [9.0, 8.0] for d in all_days}
        worst = {d: [0.0, 1.0] for d in all_days}
        self.assertLess(L.stratified_subset_pvalue(all_days, best, iterations=300), 0.01)
        self.assertGreater(L.stratified_subset_pvalue(all_days, worst, iterations=300), 0.99)
        self.assertLess(L.stratified_subset_pvalue(all_days, worst, iterations=300, lower=True), 0.01)

    def test_portfolio_mdd(self):
        total, mdd = L.portfolio_mdd({'a': [10.0], 'b': [-20.0, -20.0], 'c': [10.0]}, ['a', 'b', 'x', 'c'])
        self.assertAlmostEqual(mdd, -20.0)
        self.assertAlmostEqual(total, (1.1 * 0.8 * 1.1 - 1) * 100)

    def test_periods(self):
        self.assertEqual(L.half_of('2025-06-30'), 'first')
        self.assertEqual(L.half_of('2025-07-01'), 'second')
        self.assertEqual(L.half_year('2026-07-01'), '2026H2')
        self.assertAlmostEqual(L.trade_stats([1.0, -1.0, 2.0])['win_rate'], 200 / 3)


class StudyEndToEndTests(unittest.TestCase):
    """The study runs on synthetic snapshots and prints every verdict line."""

    def _write_fixture(self, data):
        import datetime as dt
        import json
        import random
        rng = random.Random(7)
        (data / 'krx').mkdir(parents=True)
        codes = [f'{i:05d}0' for i in range(1, 41)]
        day = dt.date(2025, 5, 1)
        days, program, dart_rows = [], {}, []
        while len(days) < 60:
            day += dt.timedelta(days=1)
            if day.weekday() >= 5:
                continue
            iso = day.isoformat()
            days.append(iso)
            snap = {'date': iso, 'ohlcv': {}, 'foreign': {}, 'institution': {}, 'names': {}, 'errors': []}
            for i, code in enumerate(codes):
                o = 10_000 + i * 100
                c = o * (1 + rng.uniform(-0.03, 0.03))
                h, l = max(o, c) * 1.01, min(o, c) * 0.99
                v = 500_000 + i * 50_000
                snap['ohlcv'][code] = [o, h, l, c, v, v * c, rng.uniform(-3, 8)]
                snap['foreign'][code] = rng.uniform(-1e9, 1e9)
                snap['institution'][code] = rng.uniform(-1e9, 1e9)
                snap['names'][code] = f'종목{i}'
                program.setdefault(code, {})[iso] = rng.uniform(-1e9, 1e9)
                if rng.random() < 0.03:
                    dart_rows.append({'stock_code': code, 'rcept_dt': iso.replace('-', ''),
                                      'report_nm': '주요사항보고서(전환사채권발행결정)'})
            (data / 'krx' / f'{iso}.json').write_text(json.dumps(snap, ensure_ascii=False), encoding='utf-8')
        (data / 'kis_program.json').write_text(json.dumps(program), encoding='utf-8')
        (data / 'dart_risk_rows.json').write_text(json.dumps({'done': [], 'rows': dart_rows}, ensure_ascii=False),
                                                  encoding='utf-8')
        return days

    def test_study_prints_all_verdicts(self):
        spec = importlib.util.spec_from_file_location(
            'r1129_study', ROOT / 'research/2026-11/ks/disclosure_flow/study.py')
        study = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(study)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            days = self._write_fixture(data)
            out = io.StringIO()
            with mock.patch.object(study, 'DATA', data), mock.patch.object(study, 'MIN_ROWS', 10), \
                    mock.patch.object(study, 'START', days[1]), mock.patch.object(study, 'END', days[-1]), \
                    mock.patch.object(study, 'SPLIT', days[30]), mock.patch.object(sys, 'argv', ['study']), \
                    mock.patch.object(L, 'stratified_subset_pvalue', wraps=lambda *a, **k: 0.5), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(study.main(), 0)
            text = out.getvalue()
            for label in ('V1_both_buy', 'V2_sum_buy', 'V3_program_buy', 'V4_flow_rank_top_half',
                          'H1 창 5거래일', 'H1 창 20거래일', '# 요약'):
                self.assertIn(label, text)
            self.assertIn('판정:', text)
            self.assertNotIn('보류(데이터 대기)', text)

    def test_study_without_data_reports_pending(self):
        spec = importlib.util.spec_from_file_location(
            'r1129_study2', ROOT / 'research/2026-11/ks/disclosure_flow/study.py')
        study = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(study)
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with mock.patch.object(study, 'DATA', Path(tmp)), mock.patch.object(sys, 'argv', ['study']), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(study.main(), 0)
            self.assertIn('H1: 보류(키 대기', out.getvalue())
            self.assertIn('V1·V2·V4: 보류', out.getvalue())


class FetchScriptTests(unittest.TestCase):
    def test_dart_without_key_waits_and_never_calls_network(self):
        dart = _load_script('r1129_fetch_dart', 'research-20261129-fetch-dart.py')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {'DART_API_KEY': ''}), \
                mock.patch.object(dart, 'KEY_FILE', Path(tmp) / 'missing.txt'), \
                mock.patch.object(dart, 'fetch_page', side_effect=AssertionError('network')), \
                mock.patch.object(sys, 'argv', ['x']):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(dart.main(), 2)
            self.assertIn('키 대기', out.getvalue())

    def test_dart_key_sources_and_key_never_printed(self):
        dart = _load_script('r1129_fetch_dart2', 'research-20261129-fetch-dart.py')
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / 'dart_api_key.txt'
            key_file.write_text('  file-key-123  \n', encoding='utf-8')
            with mock.patch.dict(os.environ, {'DART_API_KEY': ''}), mock.patch.object(dart, 'KEY_FILE', key_file):
                self.assertEqual(dart.read_key(), 'file-key-123')
            with mock.patch.dict(os.environ, {'DART_API_KEY': 'env-key-456'}), mock.patch.object(dart, 'KEY_FILE', key_file):
                self.assertEqual(dart.read_key(), 'env-key-456')
            with mock.patch.dict(os.environ, {'DART_API_KEY': 'env-key-456'}), \
                    mock.patch.object(dart, 'OUT', Path(tmp) / 'out'), \
                    mock.patch.object(dart, 'fetch_page', side_effect=dart.DartStop('OpenDART status 020: limit')), \
                    mock.patch.object(sys, 'argv', ['x', '--start', '2026-01-01', '--end', '2026-01-31']):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(dart.main(), 3)
                self.assertNotIn('env-key-456', out.getvalue())

    def test_kis_program_reply_parsing(self):
        kis = _load_script('r1129_fetch_kis', 'research-20261129-fetch-kis.py')
        reply = {'rt_cd': '0', 'output': [
            {'stck_bsop_date': '20261127', 'whol_smtn_ntby_tr_pbmn': '-1234500'},
            {'stck_bsop_date': '20261126', 'whol_smtn_ntby_tr_pbmn': '890000'},
            {'stck_bsop_date': '', 'whol_smtn_ntby_tr_pbmn': '1'}]}
        self.assertEqual(kis.parse_program_rows(reply), {'2026-11-27': -1234500.0, '2026-11-26': 890000.0})
        self.assertEqual(kis.READ_PATHS[kis.PROGRAM_PATH], 'FHPPG04650201')


if __name__ == '__main__':
    unittest.main()
