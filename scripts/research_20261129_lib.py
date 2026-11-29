"""Research only (2026-11-29): KS daytrade candidates vs disclosures and order flow.

Pure functions shared by the fetch scripts, the study and the unit tests. No
network, no orders, no writes outside the research cache folder.

Design (fixed in research/2026-11/ks/disclosure_flow/PREREG.md):
  * candidate-days  : for session D, the engine's KIS discovery rules
                      (_scan_dynamic_candidate_universe) rebuilt from D-1's
                      full-day KRX snapshot (decision before D's open)
  * outcome         : one long trade on D, bought at D's open and sold at D's
                      close (primary), or a +2.0% / -1.5% bracket on D's daily
                      high/low with the stop taken first when both are hit
  * costs           : 0.10% per side + half a tick per side + 0.18% sell tax
  * H1              : drop candidate-days with a risk disclosure (OpenDART)
                      filed in the N sessions before D
  * H2              : keep candidate-days by D-1 foreign/institution/program
                      net buying, or re-rank them by flow
"""
import datetime as dt
import math
import random
import re
import statistics

# --- KRX tick size (KOSPI/KOSDAQ unified table, 2023-01-25~) -----------------

_TICKS = ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500))


def tick_size(price):
    price = float(price)
    for bound, tick in _TICKS:
        if price < bound:
            return tick
    return 1_000


# --- costs ---------------------------------------------------------------------

SIDE_COST = 0.0010      # commission + slippage per side
SELL_TAX = 0.0018       # engine default sell_tax_bps = 18


def net_return_pct(buy_price, sell_price, side_cost=SIDE_COST, sell_tax=SELL_TAX):
    """Net % of one round trip: 0.10% + half a tick on each side, tax on the sale."""
    buy_price, sell_price = float(buy_price), float(sell_price)
    if buy_price <= 0 or sell_price <= 0:
        raise ValueError('price must be positive')
    paid = buy_price * (1 + side_cost) + tick_size(buy_price) / 2
    received = sell_price * (1 - side_cost) - tick_size(sell_price) / 2
    received *= (1 - sell_tax)
    return (received / paid - 1) * 100


def open_close_trade(bar):
    """Primary outcome: buy at the open, sell at the close. None if not tradable."""
    o, c, v = float(bar.get('open') or 0), float(bar.get('close') or 0), float(bar.get('volume') or 0)
    if o <= 0 or c <= 0 or v <= 0:
        return None
    return net_return_pct(o, c)


def bracket_trade(bar, take_profit_pct=2.0, stop_loss_pct=1.5):
    """Secondary outcome on daily OHLC. Both levels inside the day's range ->
    the stop is assumed first (conservative); neither -> sold at the close."""
    o, h, l, c, v = (float(bar.get(k) or 0) for k in ('open', 'high', 'low', 'close', 'volume'))
    if o <= 0 or c <= 0 or v <= 0:
        return None
    tp = o * (1 + take_profit_pct / 100)
    sl = o * (1 - stop_loss_pct / 100)
    if l <= sl:
        exit_price = sl
    elif h >= tp:
        exit_price = tp
    else:
        exit_price = c
    return net_return_pct(o, exit_price)


# --- candidate universe (copy of Daytrade._scan_dynamic_candidate_universe) ----

EXCLUDED_NAME_TOKENS = ('스팩', 'SPAC', 'ETN', ' ETF', '우B', '우C')


def is_common_stock(code, name):
    code = str(code or '')
    if len(code) != 6 or not code.isdigit() or not code.endswith('0'):
        return False
    return not any(token in str(name or '') for token in EXCLUDED_NAME_TOKENS)


def build_universe(prev_rows, min_price=1000, max_price=300_000, min_volume=300_000,
                   min_turnover=3_000_000_000, liquidity_count=30, momentum_count=30,
                   min_change=2.0, max_change=29.4, keep=20):
    """Candidates for session D from D-1's full-day rows.

    prev_rows: [{code, name, close, volume, turnover, change}] (D-1).
    KIS side (FHPST01710000 trading-value rank, FHPST01700000 gainers rank)
    applies the price, volume and common-share filters before ranking; the
    engine then drops names/turnover, scores, drops >= 28.5% movers and keeps
    the top `keep` by universe_score.
    """
    eligible = [r for r in prev_rows
                if is_common_stock(r.get('code'), r.get('name'))
                and min_price <= float(r.get('close') or 0) <= max_price
                and float(r.get('volume') or 0) >= min_volume]
    liquidity = sorted(eligible, key=lambda r: (-float(r.get('turnover') or 0), r['code']))[:liquidity_count]
    momentum = sorted([r for r in eligible if min_change <= float(r.get('change') or 0) <= max_change],
                      key=lambda r: (-float(r.get('change') or 0), r['code']))[:momentum_count]
    merged = {}
    for source, rows in (('liquidity', liquidity), ('momentum', momentum)):
        for rank, r in enumerate(rows, start=1):
            if float(r.get('turnover') or 0) < min_turnover:
                continue
            item = merged.setdefault(r['code'], {'code': r['code'], 'name': r.get('name', ''),
                                                 'change': float(r.get('change') or 0),
                                                 'turnover': float(r.get('turnover') or 0),
                                                 'liquidity_rank': 999, 'momentum_rank': 999})
            item[f'{source}_rank'] = min(item[f'{source}_rank'], rank)
    out = []
    for item in merged.values():
        liq, mom, chg = item['liquidity_rank'], item['momentum_rank'], item['change']
        liq_score = max(0.0, 36.0 - min(liq, 36)) if liq < 999 else 0.0
        mom_score = max(0.0, 32.0 - min(mom, 32)) if mom < 999 else 0.0
        chase = 25.0 if chg >= 28.5 else 0.0
        item['universe_score'] = round(liq_score * 1.4 + mom_score * 1.7 + min(max(chg, 0), 15) - chase, 3)
        if chg >= 28.5:      # upper_limit_watch_only: never a trading candidate
            continue
        out.append(item)
    out.sort(key=lambda x: (-x['universe_score'], x['code']))
    return out[:keep]


# --- OpenDART risk disclosures (H1) -------------------------------------------

# Primary list = the user's examples. Matched on report_nm (보고서명).
RISK_PATTERNS = (
    ('paid_in_capital_increase', re.compile(r'유상증자\s*결정')),
    ('convertible_bond', re.compile(r'전환사채권?\s*발행\s*결정')),
    ('bond_with_warrant', re.compile(r'신주인수권부사채권?\s*발행\s*결정')),
    ('trading_halt', re.compile(r'거래\s*정지')),
    ('administrative_issue', re.compile(r'관리종목\s*지정')),
    ('unfaithful_disclosure', re.compile(r'불성실\s*공시\s*법인\s*지정')),
    ('audit_opinion_denied', re.compile(r'의견\s*거절')),
)
# Secondary (reported only, not judged)
EXTRA_RISK_PATTERNS = (
    ('listing_review', re.compile(r'상장\s*적격성|실질\s*심사|상장\s*폐지')),
    ('embezzlement', re.compile(r'횡령|배임')),
    ('caution_issue', re.compile(r'투자\s*주의\s*환기')),
)
_RELIEF = re.compile(r'해제|취소|철회')


def classify_disclosure(report_nm, extra=False):
    """Risk category of one DART report name, or ''.

    A release (해제/취소/철회) of a designation is not a new risk, except a
    trading-halt release: the stock just reopened after a halt."""
    name = str(report_nm or '')
    for category, pattern in RISK_PATTERNS + (EXTRA_RISK_PATTERNS if extra else ()):
        if pattern.search(name):
            if category != 'trading_halt' and _RELIEF.search(name):
                return ''
            return category
    return ''


def risk_events(rows, extra=False):
    """{stock_code: sorted [YYYY-MM-DD]} from OpenDART list.json rows."""
    out = {}
    for row in rows:
        code = str(row.get('stock_code') or '').strip()
        rcept = str(row.get('rcept_dt') or '').strip()
        if len(code) != 6 or len(rcept) != 8 or not classify_disclosure(row.get('report_nm'), extra=extra):
            continue
        out.setdefault(code, set()).add(f'{rcept[:4]}-{rcept[4:6]}-{rcept[6:]}')
    return {k: sorted(v) for k, v in out.items()}


def flagged_by_disclosure(events, code, calendar, day_index, window):
    """True if `code` filed a risk disclosure in the `window` sessions before
    D: dated after session D-window-1 and before D (holiday filings in between
    count). Same-day filings are left out: the list API has no filing time,
    so a filing on D may come after the entry."""
    if day_index - window - 1 < 0:
        return None
    after, day = calendar[day_index - window - 1], calendar[day_index]
    return any(after < d < day for d in events.get(code, ()))


# --- flow features (H2) ---------------------------------------------------------

def flow_ratio(foreign_net, institution_net, turnover):
    if not turnover:
        return None
    return (float(foreign_net) + float(institution_net)) / float(turnover)


VARIANTS = ('V1_both_buy', 'V2_sum_buy', 'V3_program_buy', 'V4_flow_rank_top_half')


def variant_keep(variant, rows):
    """Subset of one day's candidate rows a variant keeps. Rows lacking the
    variant's feature are not kept (the study compares on rows that have it)."""
    if variant == 'V1_both_buy':
        return [r for r in rows if r.get('foreign_net') is not None and r.get('institution_net') is not None
                and r['foreign_net'] > 0 and r['institution_net'] > 0]
    if variant == 'V2_sum_buy':
        return [r for r in rows if r.get('foreign_net') is not None and r.get('institution_net') is not None
                and r['foreign_net'] + r['institution_net'] > 0]
    if variant == 'V3_program_buy':
        return [r for r in rows if r.get('program_net') is not None and r['program_net'] > 0]
    if variant == 'V4_flow_rank_top_half':
        scored = [r for r in rows if r.get('flow_ratio') is not None]
        scored.sort(key=lambda r: (-r['flow_ratio'], r['code']))
        return scored[:math.ceil(len(scored) / 2)]
    raise ValueError(variant)


# --- statistics -------------------------------------------------------------------

def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    pos = (len(values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def trade_stats(returns):
    if not returns:
        return {'n': 0}
    return {'n': len(returns), 'mean': statistics.fmean(returns), 'median': statistics.median(returns),
            'win_rate': sum(r > 0 for r in returns) / len(returns) * 100,
            'p5': percentile(returns, 0.05), 'worst': min(returns), 'sum': sum(returns)}


def portfolio_mdd(by_day, days):
    """Equal weight each day across that day's trades, compounded; days without
    trades are flat. Returns (total return %, max drawdown %)."""
    equity, peak, mdd = 1.0, 1.0, 0.0
    for d in days:
        trades = by_day.get(d) or []
        if trades:
            equity *= 1 + statistics.fmean(trades) / 100
        peak = max(peak, equity)
        mdd = min(mdd, (equity / peak - 1) * 100)
    return (equity - 1) * 100, mdd


def stratified_subset_pvalue(by_day_all, by_day_kept, iterations=2000, seed=20261129, lower=False):
    """Day-stratified random subsets: each day draws as many candidates from
    the full set as the variant kept that day. p = share of draws whose mean
    is >= the variant's (or <= with lower=True, for an excluded set)."""
    days = [d for d, kept in by_day_kept.items() if kept]
    total = sum(len(by_day_kept[d]) for d in days)
    if total == 0:
        return None
    observed = sum(sum(by_day_kept[d]) for d in days) / total
    rng = random.Random(seed)
    hits = 0
    for _ in range(iterations):
        s = 0.0
        for d in days:
            s += sum(rng.sample(by_day_all[d], len(by_day_kept[d])))
        m = s / total
        if (m <= observed) if lower else (m >= observed):
            hits += 1
    return (hits + 1) / (iterations + 1)


def half_of(day, split='2025-07-01'):
    return 'first' if day < split else 'second'


def half_year(day):
    return f"{day[:4]}H{1 if int(day[5:7]) <= 6 else 2}"


def to_iso(yyyymmdd):
    s = str(yyyymmdd)
    return f'{s[:4]}-{s[4:6]}-{s[6:8]}' if len(s) == 8 else s


def quarter_windows(start, end):
    """[(bgn, end)] YYYYMMDD windows of at most 3 months (OpenDART list.json
    limit when no corp_code is given)."""
    cur = dt.date.fromisoformat(start)
    stop = dt.date.fromisoformat(end)
    out = []
    while cur <= stop:
        month = cur.month + 3
        year = cur.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        nxt = dt.date(year, month, 1) if cur.day == 1 else dt.date(year, month, min(cur.day, 28))
        last = min(stop, nxt - dt.timedelta(days=1))
        out.append((cur.strftime('%Y%m%d'), last.strftime('%Y%m%d')))
        cur = last + dt.timedelta(days=1)
    return out
