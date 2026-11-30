"""Coin frequent-trading study (PREREG.md, commit 02f0953): H1 intraday
time-series momentum, H2 volatility breakout (+ MA5 variant), H3 grid, each
alone and as a 20% sleeve next to the running V1+W1 rule.

Data: ./data/<market>_5m.csv and _1m.csv from fetch.py (Upbit public candles,
not committed). Every market is put on one regular UTC grid starting
2017-09-25 00:00; a missing candle becomes an "empty" bar at the previous
close that can never fill an order.

  python -X utf8 study.py > results.txt
"""
import calendar
import datetime
import importlib.util
import math
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "coin_strategy", os.path.join(ROOT, "src", "portal", "trading", "model", "coin_strategy.py"))
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

DAY = 86400
STEP = 300
SLOTS = DAY // STEP  # 288 five-minute bars per UTC day


def epoch(iso):
    return calendar.timegm(datetime.datetime.fromisoformat(iso[:19]).timetuple())


T0 = epoch("2017-09-25")
T_END = epoch("2025-10-21")
MAIN = ("2019-10-21", "2025-10-21")
HALVES = (("2019-10-21", "2022-10-21"), ("2022-10-21", "2025-10-21"))
TEST = ("2018-01-15", "2019-10-21")
COINS4 = ["KRW-BTC", "KRW-ETH", "KRW-XRP", "KRW-SOL"]
COINS3 = ["KRW-BTC", "KRW-ETH", "KRW-XRP"]
FEE, FEE2 = 0.001, 0.002          # H1/H2/V1: per side incl. 0.05% slippage, plus half a tick
UPBIT, BITHUMB, BITHUMB_BASE = 0.0005, 0.0004, 0.0025
ALPHA = 0.05 / 4                  # Bonferroni over the 4 judged rules
SEED = 20261201
N_PLACEBO = 1000


# ------------------------------------------------------------------ data
def infer_ticks(t, c, real):
    """Tick per bar = smallest gap between distinct real closes in that UTC month
    (same method as research/2026-10/coin/universe/study.py `ticks`)."""
    month = pd.to_datetime(t, unit="s", utc=True).strftime("%Y-%m").to_numpy()
    out = np.zeros(len(t))
    for m in np.unique(month):
        sel = month == m
        v = np.unique(np.round(c[sel & real], 8))
        d = np.diff(v)
        d = d[d > 1e-12]
        out[sel] = d.min() if len(d) else 0.0
    return out


class Bars:
    """Regular grid of `step`-second bars on [t0, t_end)."""

    def __init__(self, market, unit=5, t0=T0, t_end=T_END):
        self.market = market
        step = unit * 60
        self.step, self.t0, self.t_end = step, t0, t_end
        df = pd.read_csv(os.path.join(DATA, f"{market}_{unit}m.csv"))
        ts = pd.to_datetime(df["t"], utc=True).dt.as_unit("s").astype("int64").to_numpy()
        n = (t_end - t0) // step
        idx = (ts - t0) // step
        ok = (idx >= 0) & (idx < n)
        idx = idx[ok]
        self.n = n
        self.real = np.zeros(n, bool)
        self.real[idx] = True
        arr = {}
        for k in "ohlc":
            a = np.full(n, np.nan)
            a[idx] = df[k].to_numpy(float)[ok]
            arr[k] = a
        c = pd.Series(arr["c"]).ffill().to_numpy()
        for k in "ohl":
            arr[k] = np.where(self.real, arr[k], c)
        self.O, self.H, self.L, self.C = arr["o"], arr["h"], arr["l"], c
        self.t = t0 + np.arange(n) * step
        self.tick = infer_ticks(self.t, self.C, self.real)
        self.first_real = int(np.flatnonzero(self.real)[0])

    @classmethod
    def synthetic(cls, o, h, l, c, real=None, tick=1.0, unit=5, t0=T0):
        """Bars from arrays (unit tests)."""
        self = cls.__new__(cls)
        self.market, self.step, self.t0 = "TEST", unit * 60, t0
        self.n = len(o)
        self.t_end = t0 + self.n * self.step
        self.real = np.ones(self.n, bool) if real is None else np.asarray(real, bool)
        self.O, self.H, self.L, self.C = (np.asarray(x, float) for x in (o, h, l, c))
        self.t = t0 + np.arange(self.n) * self.step
        self.tick = np.full(self.n, float(tick))
        self.first_real = int(np.flatnonzero(self.real)[0])
        return self

    def idx(self, sec):
        return (sec - self.t0) // self.step

    def candles(self):
        """Real bars as coin_strategy rows (cached)."""
        if getattr(self, "_candles", None) is not None:
            return self._candles
        r = np.flatnonzero(self.real)
        self._candles = [{"t": int(self.t[i]), "o": float(self.O[i]), "h": float(self.H[i]), "l": float(self.L[i]),
                 "c": float(self.C[i])} for i in r]
        return self._candles


# ------------------------------------------------------------------ costs
def buy_cost(px, tick, fee, half_tick=True):
    """Price paid per unit for a market/stop buy: (price + tick/2) x (1 + fee)."""
    return (px + (tick / 2 if half_tick else 0.0)) * (1 + fee)


def sell_net(px, tick, fee, half_tick=True):
    """Proceeds per unit for a market sell: (price - tick/2) x (1 - fee)."""
    return (px - (tick / 2 if half_tick else 0.0)) * (1 - fee)


# ------------------------------------------------------------------ metrics
def metrics(v, a, b):
    years = (b - a) / (365.25 * DAY)
    peak = np.maximum.accumulate(v)
    mdd = float((v / peak - 1).min())
    end = float(v[-1])
    cagr = (end ** (1 / years) - 1) if end > 0 else -1.0
    return {"cagr": cagr * 100, "mdd": mdd * 100, "mar": (cagr / abs(mdd)) if mdd < 0 else float("inf"),
            "total": (end - 1) * 100}


def fmt(m):
    return f"연 {m['cagr']:+6.1f}% 낙폭 {m['mdd']:6.1f}% MAR {m['mar']:5.2f} 누적 {m['total']:+7.1f}%"


def daily_returns(v, step_marks=24):
    d = v[::step_marks]
    return d[1:] / d[:-1] - 1


def newey_west_t(x, lag):
    x = np.asarray(x, float)
    n = len(x)
    mu = x.mean()
    e = x - mu
    var = e @ e / n
    for l in range(1, lag + 1):
        var += 2 * (1 - l / (lag + 1)) * (e[l:] @ e[:-l]) / n
    se = math.sqrt(var / n)
    t = mu / se if se > 0 else float("nan")
    p_one = 0.5 * math.erfc(t / math.sqrt(2))  # P(Z > t)
    return mu, t, p_one


# ------------------------------------------------------------------ sleeves
def marks_for(bars, a, b):
    """Hourly mark indices m (value uses the close of bar m-1)."""
    per_hour = 3600 // bars.step
    return np.arange(bars.idx(a), bars.idx(b) + 1, per_hour)


def sleeve_curve(bars, marks, trades):
    """trades: (e_bar, unit_cost, x_mark, unit_net, weight), in time order.
    The position is held for marks e+1 .. x_mark-1, cash from x_mark on."""
    v = np.empty(len(marks))
    cash, pos = 1.0, 0
    for e, uc, xm, un, w in trades:
        j0 = max(int(np.searchsorted(marks, e + 1)), pos)
        v[pos:j0] = cash
        invest = cash * w
        idle, qty = cash - invest, invest / uc
        j1 = max(int(np.searchsorted(marks, xm)), j0)
        if j1 > j0:
            v[j0:j1] = idle + qty * bars.C[marks[j0:j1] - 1]
        cash = idle + qty * un
        pos = j1
    v[pos:] = cash
    return v


def portfolio(curves):
    return np.mean(np.vstack(curves), axis=0)


# ------------------------------------------------------------------ H1 / H2 signals
def day_range(bars, a, b):
    d0, d1 = bars.idx(a) // SLOTS, bars.idx(b) // SLOTS
    return np.arange(d0, d1)


def exit_bar(bars, d):
    """Next UTC 00:00 open, or the last close when the data ends there."""
    x = (d + 1) * SLOTS
    if x < bars.n:
        return x, bars.O[x], bars.tick[x]
    return bars.n, bars.C[bars.n - 1], bars.tick[bars.n - 1]


def day_ok(bars, d):
    i = d * SLOTS
    return i >= 1 and not np.isnan(bars.C[i - 1]) and bars.real[i:i + SLOTS].any()


def h1_signals(bars, a, b):
    """[(day, slot, raw_entry_px)] for days with r1 > 0; buy the 23:30 open."""
    out = []
    for d in day_range(bars, a, b):
        if not day_ok(bars, d):
            continue
        i = d * SLOTS
        r1 = bars.C[i + 5] / bars.C[i - 1] - 1
        if r1 > 0:
            out.append((d, 282, bars.O[i + 282]))
    return out


def h1_diagnostic(bars, a, b):
    r1s, rl = [], []
    for d in day_range(bars, a, b):
        if not day_ok(bars, d):
            continue
        i = d * SLOTS
        _x, xpx, _tk = exit_bar(bars, d)
        r1s.append(bars.C[i + 5] / bars.C[i - 1] - 1)
        rl.append(xpx / bars.O[i + 282] - 1)
    return np.array(r1s), np.array(rl)


def h2_signals(bars, a, b, k=0.5, ma5=False):
    """[(day, slot, raw_entry_px)]: first bar whose high >= open + k x yesterday's
    range, filled at max(target, that bar's open)."""
    out = []
    for d in day_range(bars, a, b):
        if not day_ok(bars, d) or (ma5 and d < 6):
            continue
        i = d * SLOTS
        prev = slice(i - SLOTS, i)
        rp = bars.real[prev]
        if not rp.any():
            continue
        rng = bars.H[prev][rp].max() - bars.L[prev][rp].min()
        if ma5:
            closes = [bars.C[i - SLOTS * j - 1] for j in range(5)]  # d-1 .. d-5
            if any(np.isnan(closes)) or not closes[0] > sum(closes) / 5:
                continue
        target = bars.O[i] + k * rng
        hit = bars.real[i:i + SLOTS] & (bars.H[i:i + SLOTS] >= target)
        if not hit.any():
            continue
        s = int(hit.argmax())
        out.append((d, s, max(target, bars.O[i + s])))
    return out


def day_trades(bars, signals, fee):
    """All-in day trades: buy at the signal price, sell at the next 00:00 open."""
    out = []
    for d, s, px in signals:
        e = d * SLOTS + s
        x, xpx, xtk = exit_bar(bars, d)
        out.append((e, buy_cost(px, bars.tick[e], fee), x, sell_net(xpx, xtk, fee), 1.0))
    return out


def trade_returns(trades):
    return np.array([un / uc - 1 for _e, uc, _x, un, _w in trades])


def placebo(coins, sigs, a, b, fee, rng):
    """Random days (no repeats) with the actual trades' time-of-day slots; returns
    the actual and N_PLACEBO terminal wealths (mean over coins of prod(1+r))."""
    actual, sims = [], np.zeros((N_PLACEBO, len(coins)))
    for ci, (bars, sig) in enumerate(zip(coins, sigs)):
        tr = day_trades(bars, sig, fee)
        actual.append(np.prod(1 + trade_returns(tr)) if tr else 1.0)
        if not sig:
            sims[:, ci] = 1.0
            continue
        days = np.array([d for d in day_range(bars, a, b) if day_ok(bars, d)])
        slots = np.array([s for _d, s, _p in sig])
        # per-day entry/exit lookups for all slots used
        xpx = np.array([exit_bar(bars, d)[1] for d in days])
        xtk = np.array([exit_bar(bars, d)[2] for d in days])
        xnet = sell_net(xpx, xtk, fee)
        for r in range(N_PLACEBO):
            pick = rng.choice(len(days), size=len(slots), replace=False)
            e = days[pick] * SLOTS + rng.permutation(slots)
            uc = buy_cost(bars.O[e], bars.tick[e], fee)
            sims[r, ci] = np.prod(xnet[pick] / uc)
    act = float(np.mean(actual))
    sim = sims.mean(axis=1)
    p = (1 + int((sim >= act).sum())) / (N_PLACEBO + 1)
    return act, sim, p


# ------------------------------------------------------------------ V1+W1 baseline
def v1w1_trades(bars, a, b, fee=FEE, sized=True):
    cand = bars.candles()
    raw = S.replay(cand, a, b, fee_side=fee)
    daily = [(bb["start"], bb["c"]) for bb in S.build_bars(cand, S.DAY_SEC)]
    out = []
    for et, epx, xt, xpx, why in raw:
        w = 1.0
        if sized:
            done = [x for x in daily if x[0] + DAY <= et]
            w, _vol = S.vol_weight(done)
        e, x = bars.idx(et), bars.idx(xt)
        out.append((e, buy_cost(epx, bars.tick[e], fee), x + 1, sell_net(xpx, bars.tick[x], fee), w))
    return out


# ------------------------------------------------------------------ H3 grid
def grid_window(bars, i0, i1, R, N, f_lim, c_mkt, half_tick=True):
    """One grid run on bars [i0, i1) with capital 1. Returns a dict, incl. the
    value path at bar closes. Fill rules: buy at line p only if a real bar's low
    < p, sell only if its high > p; fill at the line; a step never fills its
    opposite order in the bar it just filled."""
    P0 = bars.O[i0]
    tk0 = bars.tick[i0]
    raw = P0 * (1 - R + 2 * R * np.arange(N + 1) / N)
    lines = np.round(raw / tk0) * tk0 if tk0 > 0 else raw
    assert np.all(np.diff(lines) > 0), "grid lines collapsed on the tick"
    lows, highs, rr = bars.L[i0:i1], bars.H[i0:i1], bars.real[i0:i1]
    nb = i1 - i0
    p0_cost = buy_cost(P0, tk0, c_mkt, half_tick)
    dq, dc = np.zeros(nb), np.zeros(nb)
    cash0, sells, pair_profit = 1.0, 0, 0.0
    for i in range(N):
        bl, sl = lines[i], lines[i + 1]
        q = (1.0 / N) / (bl * (1 + f_lim))
        bh = np.flatnonzero(rr & (lows < bl))
        sh = np.flatnonzero(rr & (highs > sl))
        if i >= N // 2:  # upper half: bought at the window's first open
            cash0 -= q * p0_cost
            dq[0] += q
            holding, k, basis = True, 0, q * p0_cost
        else:
            holding, k, basis = False, -1, 0.0
        while True:
            hits = sh if holding else bh
            j = int(np.searchsorted(hits, k + 1))
            if j >= len(hits):
                break
            k = int(hits[j])
            if holding:
                dq[k] -= q
                dc[k] += q * sl * (1 - f_lim)
                sells += 1
                pair_profit += q * sl * (1 - f_lim) - basis
                holding = False
            else:
                dq[k] += q
                dc[k] -= q * bl * (1 + f_lim)
                basis = q * bl * (1 + f_lim)
                holding = True
    qty = np.cumsum(dq)
    cash = cash0 + np.cumsum(dc)
    assert cash.min() > -1e-9, "grid ran out of cash"
    c_end, tk_end = bars.C[i1 - 1], bars.tick[i1 - 1]
    exit_net = sell_net(c_end, tk_end, c_mkt, half_tick)
    final = cash[-1] + qty[-1] * exit_net
    qbar = float(qty.mean())
    r_avg = qbar * (exit_net - p0_cost)
    return {
        "r_g": final - 1, "r_bh": exit_net / p0_cost - 1, "r_avg": r_avg, "effect": final - 1 - r_avg,
        "qbar_frac": qbar * P0, "sells": sells, "pair_profit": pair_profit,
        "below_any": bool((rr & (lows < lines[0])).any()), "above_any": bool((rr & (highs > lines[-1])).any()),
        "end_below": bool(c_end < lines[0]), "end_above": bool(c_end > lines[-1]),
        "move": c_end / P0 - 1, "path": cash + qty * bars.C[i0:i1], "final": final,
    }


SLEEVE_SELLS = [0]  # completed round trips, for reporting


def grid_sleeve(bars, a, b, R, N, f_lim, c_mkt, days=30):
    """Back-to-back `days`-day grids from a; each re-centred at its start."""
    marks = marks_for(bars, a, b)
    ia, ib = bars.idx(a), bars.idx(b)
    v = np.ones(len(marks))
    cap = 1.0
    w = days * SLOTS * STEP // bars.step
    i0 = ia
    while i0 < ib:
        i1 = min(i0 + w, ib)
        g = grid_window(bars, i0, i1, R, N, f_lim, c_mkt)
        sel = (marks - 1 >= i0) & (marks - 1 < i1)
        v[sel] = cap * g["path"][marks[sel] - 1 - i0]
        cap *= g["final"]
        SLEEVE_SELLS[0] += g["sells"]
        i0 = i1
    v[-1] = cap
    return v


def mondays(a, b, days):
    s, out = epoch(a), []
    while s + days * DAY <= epoch(b):
        out.append(s)
        s += 7 * DAY
    return out


def grid_distribution(coins, a, b, R, N, days, f_lim, c_mkt, half_tick=True):
    """Per start date: list over coins of window results (path dropped)."""
    rows = []
    for s in mondays(a, b, days):
        per = []
        for bars in coins:
            i0 = bars.idx(s)
            g = grid_window(bars, i0, i0 + days * SLOTS * STEP // bars.step, R, N, f_lim, c_mkt, half_tick)
            g.pop("path")
            per.append(g)
        rows.append((s, per))
    return rows


def pct(x):
    return f"{x * 100:+.2f}%"


def describe_grid(rows, label, lag):
    allw = [g for _s, per in rows for g in per]
    rg = np.array([g["r_g"] for g in allw])
    pooled_eff = np.array([np.mean([g["effect"] for g in per]) for _s, per in rows])
    mu, t, p = newey_west_t(pooled_eff, lag)
    worst = min(allw, key=lambda g: g["r_g"])
    print(f"  {label}: 창 {len(rows)}개 x {len(rows[0][1])}코인")
    print(f"    그리드 수익 평균 {pct(rg.mean())} 중앙 {pct(np.median(rg))} 5%분위 {pct(np.percentile(rg, 5))} "
          f"최악 {pct(rg.min())} 플러스 {np.mean(rg > 0) * 100:.0f}%")
    print(f"    100% 보유 평균 {pct(np.mean([g['r_bh'] for g in allw]))} | 평균 보유 비중 {np.mean([g['qbar_frac'] for g in allw]) * 100:.0f}% | "
          f"보유 효과 평균 {pct(np.mean([g['r_avg'] for g in allw]))} | 매매 효과 평균 {pct(np.mean([g['effect'] for g in allw]))}")
    print(f"    매매 효과(3코인 평균, 시작일별) 평균 {pct(mu)} NW t {t:+.2f} 단측 p {p:.4f} | 플러스 {np.mean(pooled_eff > 0) * 100:.0f}%")
    print(f"    왕복 평균 {np.mean([g['sells'] for g in allw]):.1f}회/창, 왕복 차익(봇 표시 '그리드 수익') 평균 {pct(np.mean([g['pair_profit'] for g in allw]))}")
    print(f"    범위 이탈: 아래로 한 번이라도 {np.mean([g['below_any'] for g in allw]) * 100:.0f}% (끝에 아래 {np.mean([g['end_below'] for g in allw]) * 100:.0f}%), "
          f"위로 한 번이라도 {np.mean([g['above_any'] for g in allw]) * 100:.0f}% (끝에 위 {np.mean([g['end_above'] for g in allw]) * 100:.0f}%)")
    eb = [g for g in allw if g["end_below"]]
    if eb:
        print(f"    끝에 범위 아래인 창: 그리드 평균 {pct(np.mean([g['r_g'] for g in eb]))}, 가격 평균 {pct(np.mean([g['move'] for g in eb]))}")
    print(f"    최악 창: 그리드 {pct(worst['r_g'])}, 가격 {pct(worst['move'])}, 100% 보유 {pct(worst['r_bh'])}")
    return {"mu": mu, "t": t, "p": p}


# ------------------------------------------------------------------ helpers
def run_day_rule(coins, a, b, fee, make):
    """a, b: epoch seconds."""
    marks = marks_for(coins[0], a, b)
    curves, n_tr, rets, held = [], 0, [], 0
    for bars in coins:
        tr = day_trades(bars, make(bars, a, b), fee)
        curves.append(sleeve_curve(bars, marks, tr))
        n_tr += len(tr)
        rets += list(trade_returns(tr))
        held += sum(x - e for e, _uc, x, _un, _w in tr)
    port = portfolio(curves)
    m = metrics(port, a, b)
    m.update(trades=n_tr, per_year=n_tr / ((b - a) / (365.25 * DAY)),
             win=float(np.mean(np.array(rets) > 0) * 100) if rets else 0.0,
             avg=float(np.mean(rets) * 100) if rets else 0.0,
             expo=held / (len(coins) * (coins[0].idx(b) - coins[0].idx(a))) * 100)
    return port, m, curves


def v1w1_curve(coins, a, b, sized=True):
    ea, eb = epoch(a), epoch(b)
    marks = marks_for(coins[0], ea, eb)
    curves, n = [], 0
    for bars in coins:
        tr = v1w1_trades(bars, ea, eb, sized=sized)
        n += len(tr)
        curves.append(sleeve_curve(bars, marks, tr))
    return portfolio(curves), n


def combo_check(v, x, a, b):
    ea, eb = epoch(a), epoch(b)
    base = metrics(v, ea, eb)
    cash = metrics(0.8 * v + 0.2, ea, eb)
    comb = metrics(0.8 * v + 0.2 * x, ea, eb)
    corr = float(np.corrcoef(daily_returns(v), daily_returns(x))[0, 1])
    ok = comb["mar"] > max(base["mar"], cash["mar"])
    return {"base": base, "cash": cash, "comb": comb, "corr": corr, "ok": ok}


# ------------------------------------------------------------------ main
def main():
    np.seterr(invalid="ignore")
    print("데이터")
    B = {m: Bars(m) for m in COINS4}
    for m, bars in B.items():
        print(f"  {m}: 첫 봉 {datetime.datetime.fromtimestamp(int(bars.t[bars.first_real]), datetime.timezone.utc):%Y-%m-%d %H:%M}, "
              f"실제 봉 {int(bars.real.sum()):,}/{bars.n:,}, "
              f"주 구간 실제 봉 비율 {bars.real[bars.idx(epoch(MAIN[0])):].mean() * 100:.2f}%")
    c4 = [B[m] for m in COINS4]
    c3 = [B[m] for m in COINS3]
    ma, mb = epoch(MAIN[0]), epoch(MAIN[1])
    ta, tb = epoch(TEST[0]), epoch(TEST[1])

    # ---------------- V1+W1 baseline
    print("\n기준 V1+W1 (coin_strategy.replay, ATR x4, W1 목표 60%, 한쪽 0.10% + 반 호가)")
    v_main, n_main = v1w1_curve(c4, MAIN[0], MAIN[1])
    v_test, n_test = v1w1_curve(c3, TEST[0], TEST[1])
    print(f"  주 구간 4코인: {fmt(metrics(v_main, ma, mb))} 거래 {n_main} ({n_main / 6:.0f}회/년)")
    print(f"  시험 구간 3코인: {fmt(metrics(v_test, ta, tb))} 거래 {n_test}")
    v1_test, _ = v1w1_curve(c3, TEST[0], TEST[1], sized=False)
    print(f"  (확인) V1 비중 없이 시험 구간: {fmt(metrics(v1_test, ta, tb))}  [10-24 60분봉: +41.7% / -18.6%]")
    marks = marks_for(c4[0], ma, mb)
    ys = []
    for y0 in range(2019, 2025):
        i0 = int(np.searchsorted(marks, c4[0].idx(epoch(f"{y0}-10-21"))))
        i1 = int(np.searchsorted(marks, c4[0].idx(epoch(f"{y0 + 1}-10-21"))))
        ys.append(f"{y0}-{y0 + 1}:{(v_main[i1] / v_main[i0] - 1) * 100:+.1f}%")
    print("  연도별(10-21 기준) 누적: " + " ".join(ys))

    verdict = {}
    rng = np.random.default_rng(SEED)
    for name in ["H1", "H2", "H2-MA5"]:
        if name == "H1":
            make = lambda bars, a, b: h1_signals(bars, a, b)
        elif name == "H2":
            make = lambda bars, a, b: h2_signals(bars, a, b)
        else:
            make = lambda bars, a, b: h2_signals(bars, a, b, ma5=True)
        print(f"\n===== {name} =====")
        pm, mm, curves = run_day_rule(c4, ma, mb, FEE, make)
        print(f"  주 구간: {fmt(mm)} | 거래 {mm['trades']} ({mm['per_year']:.0f}회/년) 승률 {mm['win']:.0f}% "
              f"거래당 평균 {mm['avg']:+.3f}% 노출 {mm['expo']:.1f}%")
        for bars, cv in zip(c4, curves):
            print(f"    {bars.market}: 누적 {(cv[-1] - 1) * 100:+.1f}%")
        halves = []
        for h0, h1 in HALVES:
            _p, mh, _c = run_day_rule(c4, epoch(h0), epoch(h1), FEE, make)
            halves.append(mh)
            print(f"  {h0}~{h1}: {fmt(mh)} 거래 {mh['trades']}")
        pt, mt, _c = run_day_rule(c3, ta, tb, FEE, make)
        print(f"  시험 구간 3코인: {fmt(mt)} 거래 {mt['trades']}")
        p2, m2, _c = run_day_rule(c4, ma, mb, FEE2, make)
        print(f"  비용 2배 주 구간: {fmt(m2)}")
        p0c, m0c, _c = run_day_rule(c4, ma, mb, 0.0, make)
        print(f"  (참고) 비용 0 주 구간: {fmt(m0c)}")
        sigs = [make(bars, ma, mb) for bars in c4]
        act, sim, p = placebo(c4, sigs, ma, mb, FEE, rng)
        print(f"  무작위 진입 {N_PLACEBO}회: 실제 최종자산 {act:.3f}, 무작위 중앙 {np.median(sim):.3f} "
              f"(5~95% {np.percentile(sim, 5):.3f}~{np.percentile(sim, 95):.3f}), p = {p:.4f}")
        cm = combo_check(v_main, pm, MAIN[0], MAIN[1])
        ct = combo_check(v_test, pt, TEST[0], TEST[1])
        for lab, c in (("주", cm), ("시험", ct)):
            print(f"  결합 {lab}: V1+W1 {fmt(c['base'])} | 80%+현금 MAR {c['cash']['mar']:.2f} | "
                  f"80%+{name} {fmt(c['comb'])} | 상관 {c['corr']:+.2f}")
        gates = {
            "1 주 연수익>0": mm["cagr"] > 0,
            "2 두 반기>0": all(h["total"] > 0 for h in halves),
            "3 시험>0": mt["cagr"] > 0,
            "4 비용2배>0": m2["cagr"] > 0,
            "5 낙폭>-35%": mm["mdd"] > -35,
            f"6 무작위 p<{ALPHA}": p < ALPHA,
            "7 결합 MAR": cm["ok"] and ct["ok"],
        }
        verdict[name] = all(gates.values())
        print("  판정:", " | ".join(f"{k} {'O' if v else 'X'}" for k, v in gates.items()), "->",
              "통과" if verdict[name] else "탈락")
        if name == "H1":
            print("  진단 (비용 전, 주 구간, 마지막 30분 = 23:30 시가 -> 00:00 시가)")
            for bars in c4:
                r1, rl = h1_diagnostic(bars, ma, mb)
                up, dn = rl[r1 > 0], rl[r1 <= 0]
                corr = np.corrcoef(r1, rl)[0, 1]
                diff = up.mean() - dn.mean()
                se = math.sqrt(up.var(ddof=1) / len(up) + dn.var(ddof=1) / len(dn))
                print(f"    {bars.market}: 일수 {len(r1)}, r1>0일 때 {up.mean() * 100:+.4f}% ({len(up)}일), "
                      f"r1<=0일 때 {dn.mean() * 100:+.4f}% ({len(dn)}일), 차이 t {diff / se:+.2f}, 상관 {corr:+.3f}")

    # ---------------- H3 grid
    print("\n===== H3 그리드 (BTC·ETH·XRP) =====")
    configs = {"A": (0.10, 10), "B": (0.10, 20), "C": (0.20, 10), "D": (0.20, 20)}
    R, N = configs["D"]
    print("  [판정] D(±20%, 20단) 30일 연속 운용 슬리브, 업비트 지정가 0.05%, 시장가 0.10% + 반 호가")
    SLEEVE_SELLS[0] = 0
    gm = grid_sleeve_port(c3, MAIN, R, N, UPBIT, FEE)
    mgm = metrics(gm, ma, mb)
    print(f"  주 구간: {fmt(mgm)} | 왕복 {SLEEVE_SELLS[0]} ({SLEEVE_SELLS[0] / 6:.0f}회/년, 지정가 체결은 약 2배)")
    gh = []
    for h0, h1 in HALVES:
        v = grid_sleeve_port(c3, (h0, h1), R, N, UPBIT, FEE)
        gh.append(metrics(v, epoch(h0), epoch(h1)))
        print(f"  {h0}~{h1}: {fmt(gh[-1])}")
    gt = grid_sleeve_port(c3, TEST, R, N, UPBIT, FEE)
    mgt = metrics(gt, ta, tb)
    print(f"  시험 구간: {fmt(mgt)}")
    g2 = grid_sleeve_port(c3, MAIN, R, N, 2 * UPBIT, FEE2)
    mg2 = metrics(g2, ma, mb)
    print(f"  비용 2배 (지정가 0.10%, 시장가 0.20%): {fmt(mg2)}")
    for lab, fl, fm in (("빗썸 쿠폰 0.04%", BITHUMB, BITHUMB + 0.0005), ("빗썸 쿠폰 없음 0.25%", BITHUMB_BASE, BITHUMB_BASE + 0.0005)):
        v = grid_sleeve_port(c3, MAIN, R, N, fl, fm)
        print(f"  (참고) {lab}: {fmt(metrics(v, ma, mb))}")
    bh = metrics(portfolio([bh_curve(b_, ma, mb) for b_ in c3]), ma, mb)
    print(f"  (참고) 같은 3코인 100% 보유: {fmt(bh)}")
    print("  매주 시작 30일 창, 주 구간")
    dist = {}
    rows = grid_distribution(c3, MAIN[0], MAIN[1], R, N, 30, UPBIT, FEE)
    dist["D30"] = describe_grid(rows, "D 30일 업비트", 5)
    for bars_i, bars in enumerate(c3):
        rg = [per[bars_i]["r_g"] for _s, per in rows]
        ef = [per[bars_i]["effect"] for _s, per in rows]
        print(f"    {bars.market}: 그리드 평균 {pct(np.mean(rg))}, 매매 효과 평균 {pct(np.mean(ef))}")
    cm = combo_check(v_main, gm, MAIN[0], MAIN[1])
    ct = combo_check(v_test, gt, TEST[0], TEST[1])
    for lab, c in (("주", cm), ("시험", ct)):
        print(f"  결합 {lab}: V1+W1 {fmt(c['base'])} | 80%+현금 MAR {c['cash']['mar']:.2f} | "
              f"80%+그리드 {fmt(c['comb'])} | 상관 {c['corr']:+.2f}")
    gates = {
        "1 주 연수익>0": mgm["cagr"] > 0,
        "2 두 반기>0": all(h["total"] > 0 for h in gh),
        "3 시험>0": mgt["cagr"] > 0,
        "4 비용2배>0": mg2["cagr"] > 0,
        "5 낙폭>-35%": mgm["mdd"] > -35,
        f"6 매매효과 p<{ALPHA}": dist["D30"]["mu"] > 0 and dist["D30"]["p"] < ALPHA,
        "7 결합 MAR": cm["ok"] and ct["ok"],
    }
    verdict["H3-D"] = all(gates.values())
    print("  판정:", " | ".join(f"{k} {'O' if v else 'X'}" for k, v in gates.items()), "->",
          "통과" if verdict["H3-D"] else "탈락")

    print("\n  [참고] 설정·기간·비용별 창 분포")
    for period, (pa, pb) in (("주 구간", MAIN), ("시험 구간", TEST)):
        for key, (r_, n_) in configs.items():
            for days in (30, 90):
                lag = 5 if days == 30 else 13
                rows = grid_distribution(c3, pa, pb, r_, n_, days, UPBIT, FEE)
                describe_grid(rows, f"{period} {key}(±{int(r_ * 100)}%, {n_}단) {days}일 업비트", lag)
    print("\n  [참고] arXiv 2506.11921 확인: 비용 0 (수수료·슬리피지·호가 모두 0)")
    for period, (pa, pb) in (("주 구간", MAIN), ("시험 구간", TEST)):
        for key, (r_, n_) in configs.items():
            rows = grid_distribution(c3, pa, pb, r_, n_, 30, 0.0, 0.0, half_tick=False)
            eff = np.array([np.mean([g["effect"] for g in per]) for _s, per in rows])
            mu, t, _p = newey_west_t(eff, 5)
            print(f"    {period} {key} 30일: 매매 효과 평균 {pct(mu)} NW t {t:+.2f} (양측 p {2 * min(_p, 1 - _p):.3f}), "
                  f"그리드 평균 {pct(np.mean([g['r_g'] for _s, per in rows for g in per]))}")
    print("\n  [참고] 빗썸 쿠폰 0.04% / 쿠폰 없음 0.25%, D 30일 주 구간")
    for lab, fl, fm in (("빗썸 0.04%", BITHUMB, BITHUMB + 0.0005), ("빗썸 0.25%", BITHUMB_BASE, BITHUMB_BASE + 0.0005)):
        rows = grid_distribution(c3, MAIN[0], MAIN[1], R, N, 30, fl, fm)
        describe_grid(rows, lab, 5)

    print("\n  [참고] 체결 판정 민감도: 1분봉 vs 5분봉, D 30일, 2025-04-21 ~ 2025-10-21 매주 시작")
    a1, b1 = epoch("2025-04-21"), epoch("2025-10-21")
    for m in COINS3:
        path = os.path.join(DATA, f"{m}_1m.csv")
        if not os.path.exists(path):
            print(f"    {m}: 1분봉 없음")
            continue
        one = Bars(m, unit=1, t0=a1, t_end=b1)
        r5, r1_, s5, s1 = [], [], [], []
        for s in mondays("2025-04-21", "2025-10-21", 30):
            g5 = grid_window(B[m], B[m].idx(s), B[m].idx(s) + 30 * SLOTS, R, N, UPBIT, FEE)
            g1 = grid_window(one, one.idx(s), one.idx(s) + 30 * 1440, R, N, UPBIT, FEE)
            r5.append(g5["r_g"]); r1_.append(g1["r_g"]); s5.append(g5["sells"]); s1.append(g1["sells"])
        print(f"    {m}: 창 {len(r5)}개, 그리드 평균 5분봉 {pct(np.mean(r5))} / 1분봉 {pct(np.mean(r1_))}, "
              f"왕복 평균 5분봉 {np.mean(s5):.1f} / 1분봉 {np.mean(s1):.1f}")

    print("\n판정 요약:", verdict)


def grid_sleeve_port(coins, period, R, N, f_lim, c_mkt):
    a, b = epoch(period[0]), epoch(period[1])
    return portfolio([grid_sleeve(bars, a, b, R, N, f_lim, c_mkt) for bars in coins])


def bh_curve(bars, a, b):
    marks = marks_for(bars, a, b)
    i0 = bars.idx(a)
    return bars.C[marks - 1] / bars.O[i0] if i0 >= 1 else np.ones(len(marks))


if __name__ == "__main__":
    main()
