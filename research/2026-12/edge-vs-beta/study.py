"""Edge vs beta — research/2026-12/edge-vs-beta (see PREREG.md, commit d86fc01; 94b1859 before the 2026-12-03 history rewrite).

Read-only. Standard library only. SQLite databases are opened with a
`file:...?mode=ro` URI; nothing is written except stdout. No broker, FireGate
or app-server calls.

  python -X utf8 -I research/2026-12/edge-vs-beta/study.py --yahoo-csv <csv> > results.txt

The statistics follow the residual-edge idea of tradermonty/claude-trading-skills
(skills/residual-edge-analyzer, MIT, commit 59c40f0): intercept OLS of strategy
returns on a declared baseline, Newey-West HAC as a robustness check. The code
here is an independent implementation (the reference CLI writes files, so it was
not imported).
"""
import argparse
import csv
import datetime as dt
import glob
import io
import json
import math
import os
import re
import sqlite3
import sys
import urllib.parse
from collections import defaultdict
from pathlib import Path

def _default_data_dir():
    """Runtime data folder: $STOCK8_DATA, else the nearest checkout that has data/live/trading.db.

    A git worktree (.claude/worktrees/<name>) has no runtime data, so walk up to the
    main checkout instead of hard-coding a machine-specific path.
    """
    env = os.environ.get("STOCK8_DATA")
    if env:
        return Path(env)
    root = Path(__file__).resolve().parents[3]
    for candidate in (root, *root.parents):
        if (candidate / "data" / "live" / "trading.db").is_file():
            return candidate / "data"
    return root / "data"


DATA = _default_data_dir()
DEFAULT_YAHOO = Path(__file__).resolve().parents[3] / "data" / "research-20261202-edge-vs-beta" / "yahoo_daily.csv"

KS_FEE = 0.00015            # _KR_FEE_RATE (daytrade_engine.py), commission_bps 1.5
US_FEE = 0.0025             # FireGate commissionRate 0.25 / KIS_US_ONLINE_COMMISSION_RATE
SEC_FEE = 20.60 / 1e6       # SEC Fee Rate Advisory 2026-2 (effective 2026-04-04)
DELTA = 0.001               # meaningful alpha for the verdict: 0.10 %/day
DELTAS = (0.001, 0.002)
N_MIN = 20
POWER = 0.80
LEVEL = 0.05
PRICE_TOLERANCE = 0.005     # archive vs Yahoo open/close
RANGE_SLACK = 0.001         # fill price vs [low, high]

STRATEGY_ID = "paper_regime_trend"
REGIME_ETFS = {"114800": "BEAR", "252670": "BEAR", "251340": "BEAR", "122630": "BULL", "233740": "BULL"}
KS_ARCHIVE_SYMBOLS = ("069500", "229200", "122630", "233740", "252670", "114800", "251340")
ENABLED = {
    "LIVE": {"start": "2026-12-01", "end": "2026-12-02", "gaps": []},
    "PAPER": {"start": "2026-11-09", "end": "2026-12-02", "gaps": [("2026-11-16", "2026-11-25")]},
}
SOXL_ANCHOR_DATE = "2026-10-30"
SOXL_END = "2026-12-01"
SOXL_POST_RELINK_FROM = "2026-11-25"
RELINK_AT = "2026-11-27 22:09:38"


# ---------------------------------------------------------------- statistics

def _betacf(a, b, x):
    tiny, eps = 1e-300, 3e-16
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 20000):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def betainc(a, b, x):
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_two_sided_p(t, df):
    if math.isinf(t):
        return 0.0
    return betainc(df / 2.0, 0.5, df / (df + t * t))


def t_cdf(t, df):
    p = 0.5 * t_two_sided_p(t, df)
    return 1.0 - p if t > 0 else p


def t_ppf(q, df):
    lo, hi = -1000.0, 1000.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if t_cdf(mid, df) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def _stat(est, se, df, tcrit):
    if se > 0:
        t = est / se
        return t, t_two_sided_p(t, df), (est - tcrit * se, est + tcrit * se)
    if est == 0:
        return 0.0, 1.0, (est, est)
    return math.copysign(math.inf, est), 0.0, (est, est)


def hac_lags(n):
    return min(max(0, int(math.floor(4 * (n / 100.0) ** (2.0 / 9.0)))), n - 1)


def _hac_cov(x, res, lags):
    """Newey-West covariance of (alpha, beta) with Bartlett weights and n/(n-2)."""
    n = len(x)
    sx, sxx2 = sum(x), sum(v * v for v in x)
    det = n * sxx2 - sx * sx
    inv = [[sxx2 / det, -sx / det], [-sx / det, n / det]]
    meat = [[0.0, 0.0], [0.0, 0.0]]
    for xi, e in zip(x, res):
        row = (1.0, xi)
        for i in range(2):
            for j in range(2):
                meat[i][j] += e * e * row[i] * row[j]
    for lag in range(1, lags + 1):
        w = 1.0 - lag / (lags + 1.0)
        for t in range(lag, n):
            cur, prev = (1.0, x[t]), (1.0, x[t - lag])
            prod = res[t] * res[t - lag]
            for i in range(2):
                for j in range(2):
                    meat[i][j] += w * prod * (cur[i] * prev[j] + prev[i] * cur[j])
    corr = n / (n - 2.0)

    def mul(a, b):
        return [[sum(a[i][k] * b[k][j] for k in range(2)) for j in range(2)] for i in range(2)]
    cov = mul(mul(inv, meat), inv)
    return [[v * corr for v in row] for row in cov]


def ols(x, y):
    """y = alpha + beta * x. None when n < 3 or x has no variance."""
    n = len(x)
    if n < 3 or n != len(y):
        return None
    xb, yb = sum(x) / n, sum(y) / n
    sxx = sum((v - xb) ** 2 for v in x)
    if sxx <= 1e-18:
        return None
    sxy = sum((a - xb) * (b - yb) for a, b in zip(x, y))
    beta = sxy / sxx
    alpha = yb - beta * xb
    res = [b - alpha - beta * a for a, b in zip(x, y)]
    sse = sum(e * e for e in res)
    df = n - 2
    s = math.sqrt(sse / df)
    se_a, se_b = s * math.sqrt(1.0 / n + xb * xb / sxx), s / math.sqrt(sxx)
    sst = sum((v - yb) ** 2 for v in y)
    tcrit = t_ppf(1 - LEVEL / 2, df)
    t_a, p_a, ci_a = _stat(alpha, se_a, df, tcrit)
    t_b, p_b, ci_b = _stat(beta, se_b, df, tcrit)
    lags = hac_lags(n)
    cov = _hac_cov(x, res, lags)
    hse_a, hse_b = math.sqrt(max(0.0, cov[0][0])), math.sqrt(max(0.0, cov[1][1]))
    ht_a, hp_a, _ = _stat(alpha, hse_a, df, tcrit)
    ht_b, hp_b, _ = _stat(beta, hse_b, df, tcrit)
    return {
        "n": n, "alpha": alpha, "beta": beta, "se_alpha": se_a, "se_beta": se_b,
        "t_alpha": t_a, "p_alpha": p_a, "ci_alpha": ci_a, "t_beta": t_b, "p_beta": p_b, "ci_beta": ci_b,
        "resid_sd": s, "r2": (1 - sse / sst) if sst > 0 else float("nan"), "xbar": xb, "sx2": sxx / n,
        "hac_lags": lags, "hac_se_alpha": hse_a, "hac_p_alpha": hp_a, "hac_se_beta": hse_b, "hac_p_beta": hp_b,
    }


def paired(diffs):
    n = len(diffs)
    if n < 2:
        return None
    m = sum(diffs) / n
    sd = math.sqrt(sum((d - m) ** 2 for d in diffs) / (n - 1))
    se = sd / math.sqrt(n)
    tcrit = t_ppf(1 - LEVEL / 2, n - 1)
    t, p, ci = _stat(m, se, n - 1, tcrit)
    return {"n": n, "mean": m, "sd": sd, "t": t, "p": p, "ci": ci}


def required_n(sigma, delta, k=1.0, level=LEVEL, power=POWER, cap=10 ** 7):
    """Smallest n with n >= (t(1-level/2, n-2) + t(power, n-2))^2 * sigma^2 * k / delta^2."""
    if sigma is None or not sigma > 0 or not delta > 0:
        return None
    z = 1.959963984540054 + 0.8416212335729143
    scale = sigma * sigma * k / (delta * delta)
    n = max(3, math.ceil(z * z * scale))
    while n < cap:
        df = n - 2
        need = (t_ppf(1 - level / 2, df) + t_ppf(power, df)) ** 2 * scale
        if n >= need:
            return n
        n += 1
    return None


def verdict(reg, delta=DELTA, n_min=N_MIN):
    if reg is None or reg["n"] < n_min:
        return "판정 불가"
    if reg["p_alpha"] < LEVEL:
        return "엣지" if reg["alpha"] > 0 else "음의 알파"
    if reg["ci_alpha"][1] < delta:
        return "베타" if reg["p_beta"] < LEVEL else "엣지 없음(베타 불명확)"
    return "판정 불가"


def hac_warning(reg):
    if reg is None:
        return ""
    return "강건성 경고(HAC로 α 유의성이 바뀜)" if (reg["p_alpha"] < LEVEL) != (reg["hac_p_alpha"] < LEVEL) else ""


def compound(returns):
    w = 1.0
    for r in returns:
        w *= 1.0 + r
    return w - 1.0


# ---------------------------------------------------------------- data access

def open_ro(path):
    """Read-only SQLite connection (URI mode=ro)."""
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(str(p))
    uri = "file:" + urllib.parse.quote(p.as_posix(), safe="/:") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def config_value(conn, key):
    try:
        row = conn.execute("select value from trading_config where key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def extra_etfs(conn, mode):
    if mode != "PAPER":
        return {}
    out = {}
    for item in str(config_value(conn, "daytrade_regime_trend_extra_etfs") or "").split(","):
        parts = [p.strip().upper() for p in item.split(":")]
        if len(parts) == 3 and parts[1] in ("BULL", "BEAR") and parts[0].isalnum():
            out[parts[0]] = parts[1]
    return out


def load_regime_fills(conn, symbols):
    """trade_log fills of paper_regime_trend per PREREG, plus filter-stage counts."""
    counts = defaultdict(int)
    seen, fills = set(), []
    rows = conn.execute("select event_type, symbol, action, order_no, filled_qty, filled_price, raw_response, created "
                        "from trade_log where event_type like 'DT_KS_%' order by created").fetchall()
    for event, symbol, action, order_no, qty, price, raw, created in rows:
        counts["DT_KS_ 행"] += 1
        if event.endswith("_PENDING") or event.endswith("_ERROR"):
            continue
        counts["_PENDING/_ERROR 아님"] += 1
        if not (qty or 0) > 0 or not (price or 0) > 0:
            continue
        try:
            sid = (json.loads(raw or "{}") or {}).get("strategy_id")
        except ValueError:
            sid = None
        if sid != STRATEGY_ID:
            counts["다른 전략 체결(제외)"] += 1
            continue
        if str(symbol) not in symbols:
            counts["대상 ETF 아님(제외)"] += 1
            continue
        side = str(action or "").upper()
        if side not in ("BUY", "SELL"):
            continue
        key = (str(order_no), side, int(qty), float(price))
        if order_no and key in seen:
            counts["중복(제외)"] += 1
            continue
        seen.add(key)
        fills.append({"day": str(created)[:10], "time": str(created)[11:19], "symbol": str(symbol), "side": side,
                      "qty": int(qty), "price": float(price), "order_no": str(order_no or "")})
    counts["선별된 체결"] = len(fills)
    return fills, dict(counts)


def load_verification(directory):
    out = []
    for path in sorted(glob.glob(str(Path(directory) / "*.json"))):
        try:
            records = json.load(open(path, encoding="utf-8")).get("records", [])
        except (OSError, ValueError):
            continue
        for r in records:
            if r.get("market") != "KS" or r.get("broker_status") != "FILLED":
                continue
            qty, price = int(r.get("filled_qty") or 0), float(r.get("filled_price") or 0)
            if qty > 0 and price > 0 and str(r.get("side", "")).upper() in ("BUY", "SELL"):
                out.append({"day": str(r.get("at", ""))[:10], "time": str(r.get("at", ""))[11:19],
                            "symbol": str(r.get("symbol")), "side": str(r["side"]).upper(), "qty": qty,
                            "price": price, "order_no": str(r.get("order_no") or "")})
    return out


def load_archive(directory):
    out = {}
    for path in sorted(glob.glob(str(Path(directory) / "2026-*.json"))):
        try:
            payload = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        day = payload.get("date") or Path(path).stem
        for sym, bars in (payload.get("bars") or {}).items():
            if bars:
                o, c = float(bars[0].get("open") or 0), float(bars[-1].get("close") or 0)
                if o > 0 and c > 0:
                    out[(sym, day)] = {"open": o, "close": c, "source": "archive",
                                       "span": f"{bars[0].get('time')}-{bars[-1].get('time')}"}
    return out


def load_yahoo(path):
    out = {}
    with open(path, encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            vals = {k: float(row.get(k) or 0) for k in ("open", "high", "low", "close", "dividends", "splits")}
            if vals["close"] > 0:
                out[(row["symbol"], row["date"])] = {**vals, "source": "yahoo"}
    return out


def merge_ks_prices(archive, yahoo):
    merged, subs = {}, []
    for key in set(archive) | {k for k in yahoo if k[0] in KS_ARCHIVE_SYMBOLS}:
        a, y = archive.get(key), yahoo.get(key)
        if a and y and y["open"] > 0:
            if abs(a["open"] / y["open"] - 1) > PRICE_TOLERANCE or abs(a["close"] / y["close"] - 1) > PRICE_TOLERANCE:
                merged[key] = {"open": y["open"], "close": y["close"], "source": "yahoo(대체)"}
                subs.append((key, a, y))
                continue
        if a:
            merged[key] = a
        elif y and y["open"] > 0:
            merged[key] = {"open": y["open"], "close": y["close"], "source": "yahoo"}
    return merged, subs


def enabled_days(calendar, mode):
    spec = ENABLED[mode]
    out = []
    for day in calendar:
        if spec["start"] <= day <= spec["end"] and not any(a <= day <= b for a, b in spec["gaps"]):
            out.append(day)
    return out


# ---------------------------------------------------------------- KS daily P&L

def ks_daily(fills, verif, prices, calendar, days, fee=KS_FEE):
    """Mark-to-market daily P&L per PREREG. Returns (rows, notes)."""
    by, vby = defaultdict(list), defaultdict(list)
    for f in fills:
        by[(f["day"], f["symbol"])].append(f)
    for v in verif:
        vby[(v["day"], v["symbol"])].append(v)
    enabled = set(days)
    carry, rows, notes = {}, [], []

    def prev_day(day):
        i = calendar.index(day)
        return calendar[i - 1] if i > 0 else None

    def next_day(day):
        i = calendar.index(day)
        return calendar[i + 1] if i + 1 < len(calendar) else None

    for day in days:
        syms = sorted({s for (d, s) in by if d == day} | set(carry))
        parts, attempted = [], bool(syms)
        pday = prev_day(day)
        for sym in syms:
            p0 = carry.pop(sym, 0)
            legs = by.get((day, sym), [])
            status = "정상"

            def end_of(items):
                return p0 + sum(x["qty"] for x in items if x["side"] == "BUY") - sum(x["qty"] for x in items if x["side"] == "SELL")
            end = end_of(legs)
            if end != 0:
                alt = vby.get((day, sym), [])
                if alt and end_of(alt) == 0:
                    notes.append(f"{day} {sym}: 수량 불일치(trade_log 기준 끝 보유 {end:+d}) → 검증 장부 {len(alt)}건으로 보정")
                    legs, end, status = alt, 0, "보정"
                else:
                    notes.append(f"{day} {sym}: 수량 불일치(끝 보유 {end:+d}), 검증 장부로도 맞지 않음(장부 {len(alt)}건)")
            if end < 0:
                notes.append(f"{day} {sym}: 매도가 매수보다 {-end}주 많음 → 제외")
                continue
            px, ppx = prices.get((sym, day)), prices.get((sym, pday)) if pday else None
            if px is None or (p0 and ppx is None):
                notes.append(f"{day} {sym}: 가격 없음 → 제외")
                continue
            buy_amt = sum(x["qty"] * x["price"] for x in legs if x["side"] == "BUY")
            sell_amt = sum(x["qty"] * x["price"] for x in legs if x["side"] == "SELL")
            mtm_open = p0 * ppx["close"] if p0 else 0.0
            pnl_gross = sell_amt - buy_amt + end * px["close"] - mtm_open
            if end > 0:
                nxt = next_day(day)
                if nxt in enabled:
                    carry[sym] = end
                    notes.append(f"{day} {sym}: 끝 보유 {end}주 종가 평가 후 {nxt}로 이월")
                else:
                    notes.append(f"{day} {sym}: 끝 보유 {end}주 종가 평가 후 버림(다음 거래일 {nxt}은 켜진 날 아님)")
                status = status + "+잔여평가"
            parts.append({"symbol": sym, "side": REGIME_ETFS.get(sym, "?"), "buy": buy_amt, "sell": sell_amt,
                          "notional": buy_amt + mtm_open, "pnl_gross": pnl_gross, "traded": buy_amt + sell_amt,
                          "status": status, "open": px["open"], "close": px["close"], "legs": len(legs)})
        if attempted and not parts:
            notes.append(f"{day}: 유효 거래가 모두 제외되어 표본에서 뺌")
            continue
        b0, b1 = prices.get(("069500", pday)) if pday else None, prices.get(("069500", day))
        if not b0 or not b1:
            notes.append(f"{day}: 069500 가격 없음 → 표본에서 뺌")
            continue
        notional = sum(p["notional"] for p in parts)
        pnl_g = sum(p["pnl_gross"] for p in parts)
        traded = sum(p["traded"] for p in parts)
        row = {"day": day, "parts": parts, "notional": notional, "pnl_gross": pnl_g, "traded": traded,
               "B1": b1["close"] / b0["close"] - 1}
        for tag, mult in (("", 1.0), ("_2x", 2.0)):
            cost = fee * mult * traded
            row["cost" + tag] = cost
            row["R_net" + tag] = (pnl_g - cost) / notional if notional > 0 else 0.0
        row["R_gross"] = pnl_g / notional if notional > 0 else 0.0
        if notional > 0:
            raw = sum(p["notional"] / notional * (p["close"] / p["open"] - 1) for p in parts if p["notional"] > 0)
            row.update(B2_gross=raw, B2_net=raw - 2 * fee, B2_net_2x=raw - 4 * fee)
        rows.append(row)
    return rows, notes


def ks_cross_check(fills, verif):
    vmap = defaultdict(list)
    for v in verif:
        if v["order_no"]:
            vmap[v["order_no"]].append(v)
    matched = qty_diff = price_diff = missing = 0
    for f in fills:
        cands = [v for v in vmap.get(f["order_no"], []) if v["side"] == f["side"]]
        if not cands:
            missing += 1
            continue
        matched += 1
        v = cands[0]
        qty_diff += v["qty"] != f["qty"]
        price_diff += abs(v["price"] / f["price"] - 1) > 0.001
    return {"matched": matched, "missing_in_ledger": missing, "qty_diff": qty_diff, "price_diff": price_diff}


# ---------------------------------------------------------------- SOXL

def _fg_date(text):
    text = str(text or "").strip()
    for fmt in ("%Y. %m. %d", "%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(text[:12], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text[:10]


def _commission(raw, price, qty, unverified=False):
    try:
        value = float(raw or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 and not unverified else round(price * qty * US_FEE, 4)


def soxl_inputs(backup, conn):
    pf = backup["portfolio"]
    anchor = {"qty": int(pf["holdingQty"]), "cash": float(pf["seed"]) - float(pf["totalBuy"]) + float(pf["totalSell"]),
              "seed": float(pf["seed"]), "avg": float(pf.get("avgPrice") or 0)}

    def tx(t, origin):
        side = "BUY" if str(t.get("type")).lower() == "buy" else "SELL"
        qty, price = int(t["size"]), float(t["price"])
        return {"date": _fg_date(t.get("date")), "side": side, "qty": qty, "price": price, "origin": origin,
                "commission": _commission(t.get("commission"), price, qty, bool(t.get("commissionUnverified")))}
    history = sorted((tx(t, "FireGate 백업") for t in backup.get("transactions", [])), key=lambda r: r["date"])
    post = [tx(t, "relink 계획") for t in (backup.get("plan") or {}).get("transactions", [])]
    rows = conn.execute("select trade_date, action, filled_qty, filled_price, commission from cycle_trade "
                        "where symbol = 'SOXL' and status = 'FILLED' and trade_date >= ? order by created",
                        (SOXL_POST_RELINK_FROM,)).fetchall()
    for day, action, qty, price, comm in rows:
        qty, price = int(qty or 0), float(price or 0)
        if qty > 0 and price > 0:
            post.append({"date": str(day)[:10], "side": str(action).upper(), "qty": qty, "price": price,
                         "origin": "cycle_trade", "commission": _commission(comm, price, qty)})
    post.sort(key=lambda r: r["date"])
    final = (backup.get("plan") or {}).get("final") or {}
    checks = {"plan_final_cash": (float(final["seed"]) - float(final["totalBuy"]) + float(final["totalSell"]))
              if final.get("totalBuy") is not None else None,
              "plan_final_qty": final.get("holdingQty")}
    return anchor, history, post, checks


def align_dates(txs, bars, calendar):
    shifted, flagged = [], []
    for t in txs:
        day = t["date"]
        bar = bars.get(day)

        def inside(b):
            return b and b["low"] * (1 - RANGE_SLACK) <= t["price"] <= b["high"] * (1 + RANGE_SLACK)
        if inside(bar):
            continue
        prior = [d for d in calendar if d < day]
        if prior and inside(bars.get(prior[-1])):
            shifted.append((day, prior[-1], t))
            t["date"] = prior[-1]
        else:
            flagged.append((day, t))
            if day not in bars and prior:
                t["date"] = prior[-1]
    return shifted, flagged


def apply_splits(txs, anchor, bars):
    """Convert ledger units across splits (Yahoo prices are split-adjusted)."""
    notes = []
    for day, b in sorted(bars.items()):
        ratio = b.get("splits") or 0
        if ratio and ratio != 1:
            for t in txs:
                if t["date"] < day:
                    t["qty"], t["price"] = round(t["qty"] * ratio), t["price"] / ratio
            if anchor and SOXL_ANCHOR_DATE < day:
                anchor["qty"] = round(anchor["qty"] * ratio)
            notes.append(f"{day} 분할 {ratio}")
    return notes


def soxl_path(start_state, txs, bars, days, gross=False, flows=None):
    """Daily equity path. start_state = (cash, qty) at the close of days[0]."""
    by = defaultdict(list)
    for t in txs:
        by[t["date"]].append(t)
    cash, qty = start_state
    flows = flows or {}
    path = [{"day": days[0], "cash": cash, "qty": qty, "close": bars[days[0]]["close"],
             "equity": cash + qty * bars[days[0]]["close"], "flow": 0.0}]
    for day in days[1:]:
        for t in by.get(day, []):
            amt = t["qty"] * t["price"]
            if t["side"] == "BUY":
                cash -= amt + (0 if gross else t["commission"])
                qty += t["qty"]
            else:
                cash += amt - (0 if gross else t["commission"] + amt * SEC_FEE)
                qty -= t["qty"]
        flow = 0.0
        if day in flows:
            new_cash, new_qty = flows[day]
            flow = (new_cash - cash) + (new_qty - qty) * bars[day]["close"]
            cash, qty = new_cash, new_qty
        close = bars[day]["close"]
        path.append({"day": day, "cash": cash, "qty": qty, "close": close, "equity": cash + qty * close, "flow": flow})
    for prev, cur in zip(path, path[1:]):
        change = cur["equity"] - prev["equity"] - cur["flow"]
        cur["r_equity"] = change / prev["equity"] if prev["equity"] > 0 else None
        deployed = prev["qty"] * prev["close"]
        cur["r_deployed"] = change / deployed if deployed > 0 else None
        cur["r_soxl"] = cur["close"] / prev["close"] - 1
    return path


def realized_window(anchor, txs, days):
    """Moving-average realized P&L over the window (for the tax line only)."""
    qty, avg, realized = anchor["qty"], anchor["avg"], 0.0
    for t in sorted((t for t in txs if days[0] < t["date"] <= days[-1]), key=lambda r: r["date"]):
        if t["side"] == "BUY":
            avg = (avg * qty + t["qty"] * t["price"] + t["commission"]) / (qty + t["qty"])
            qty += t["qty"]
        else:
            realized += t["qty"] * (t["price"] - avg) - t["commission"] - t["qty"] * t["price"] * SEC_FEE
            qty -= t["qty"]
    return realized


def snapshots(conn):
    out = []
    for created, msg in conn.execute("select created, message from trade_log where event_type = "
                                     "'IB_BROKER_HOLDING_SNAPSHOT_ALIGNED' order by created"):
        m = re.search(r"broker_qty=(\d+)", msg or "")
        if m:
            out.append((str(created)[:19], int(m.group(1))))
    return out


def last_complete_session(kst_text, calendar):
    kst = dt.datetime.strptime(kst_text, "%Y-%m-%d %H:%M:%S")
    offset = 13 if kst < dt.datetime(2026, 11, 1, 15, 0) else 14  # EDT until 11-01 02:00 ET
    et = kst - dt.timedelta(hours=offset)
    done = [d for d in calendar if dt.datetime.strptime(d, "%Y-%m-%d") + dt.timedelta(hours=16) <= et]
    return done[-1] if done else None


def sell_messages(conn):
    out = []
    for created, msg in conn.execute("select created, message from trade_log where event_type = "
                                     "'IB_PARTIAL_SELL_FILLED' order by created"):
        m = re.search(r"재투입 가능금 \$([\d.]+)", msg or "")
        if m:
            out.append((str(created)[:19], float(m.group(1))))
    return out


# ---------------------------------------------------------------- reporting

def pct(v, digits=3):
    return "—" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v * 100:+.{digits}f}%"


def num(v, digits=4):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    return f"{v:.{digits}f}"


def fmt_reg(label, reg):
    if reg is None:
        return [f"  {label}: 회귀 불가(관측치 3개 미만 또는 기준선 분산 0)"]
    lo, hi = reg["ci_alpha"]
    blo, bhi = reg["ci_beta"]
    return [
        f"  {label}: n={reg['n']}",
        f"    α(일) {pct(reg['alpha'])}  SE {pct(reg['se_alpha'])}  t {num(reg['t_alpha'], 2)}  p {num(reg['p_alpha'])}  "
        f"95%CI [{pct(lo)}, {pct(hi)}]",
        f"    β {num(reg['beta'], 3)}  SE {num(reg['se_beta'], 3)}  t {num(reg['t_beta'], 2)}  p {num(reg['p_beta'])}  "
        f"95%CI [{num(blo, 3)}, {num(bhi, 3)}]",
        f"    R² {num(reg['r2'], 3)}  잔차 표준편차(일) {pct(reg['resid_sd'])}  "
        f"HAC(시차 {reg['hac_lags']}) α p {num(reg['hac_p_alpha'])} β p {num(reg['hac_p_beta'])} {hac_warning(reg)}",
    ]


def k_factor(reg):
    return 1.0 + reg["xbar"] ** 2 / reg["sx2"] if reg and reg["sx2"] > 0 else 1.0


def need_lines(label, reg, proxy=None, unit="일", convert=None):
    src, use = "자기 잔차", reg
    if reg is None or reg["n"] < 5:
        src, use = ("대리 추정(다른 모드 같은 전략·기준선)", proxy) if proxy else ("산출 불가", None)
    if use is None:
        return [f"  필요 표본 {label}: 산출 불가(잔차 변동성 추정 불가)"]
    sigma, k = use["resid_sd"], k_factor(use)
    out = [f"  필요 표본 {label} [{src}: σ_ε {pct(sigma)}, k {num(k, 3)}]"]
    for d in DELTAS:
        n = required_n(sigma, d, k)
        extra = f" (켜진 날 환산 약 {math.ceil(n / convert)}일)" if (n and convert) else ""
        ref = required_n(sigma, d, 1.0)
        out.append(f"    δ={d * 100:.2f}%/일 → {n if n else '산출 불가'}{unit}{extra}  [참고: 기준선 평균 0 가정(k=1)이면 {ref}{unit}]")
    return out


def describe(label, returns):
    if not returns:
        return f"  {label}: 관측 없음"
    n = len(returns)
    mean = sum(returns) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in returns) / (n - 1)) if n > 1 else float("nan")
    wins = sum(r > 0 for r in returns)
    return f"  {label}: n={n} 누적 {pct(compound(returns), 2)} 평균 {pct(mean)} 표준편차 {pct(sd)} 양수일 {wins}/{n}"


def mask(text):
    return re.sub(r"(?<![\d.])\d{8,}", lambda m: m.group(0)[:4] + "****", text)


def ks_section(mode, conn, verif_dir, prices, calendar, out, proxy=None):
    symbols = {**REGIME_ETFS, **extra_etfs(conn, mode)}
    fills, counts = load_regime_fills(conn, symbols)
    verif = [v for v in load_verification(verif_dir) if v["symbol"] in symbols]
    days = enabled_days(calendar, mode)
    rows, notes = ks_daily(fills, verif, prices, calendar, days)
    out.append(f"## 국내 방향 추세 — {mode}")
    out.append(f"  선별 단계: {counts}")
    out.append(f"  추가 ETF 설정: {extra_etfs(conn, mode) or '없음'}")
    out.append(f"  검증 장부 대조(주문번호 기준): {ks_cross_check(fills, verif)}")
    out.append(f"  켜진 날({len(days)}): {', '.join(days)}")
    for n in notes:
        out.append("  보정/제외: " + n)
    out.append("  일별 (금액 원, 수익률은 실제 투입금 기준):")
    out.append("    날짜        거래  종목(방향)                         투입금          비용전손익     수수료   R_비용후   B1(069500)  B2_비용후")
    for r in rows:
        names = " ".join(f"{p['symbol']}{'L' if p['side'] == 'BULL' else 'S'}{'*' if p['status'] != '정상' else ''}" for p in r["parts"])
        out.append(f"    {r['day']}  {sum(p['legs'] for p in r['parts']):>4}  {names:<32} {r['notional']:>14,.0f} {r['pnl_gross']:>14,.0f} "
                   f"{r['cost']:>8,.0f} {pct(r['R_net']):>9} {pct(r['B1']):>11} {pct(r.get('B2_net')):>10}")
    traded = [r for r in rows if r["notional"] > 0]
    max_n = max((r["notional"] for r in rows), default=0)
    out.append(describe("전략 R_비용후(켜진 날, 무거래 0)", [r["R_net"] for r in rows]))
    out.append(describe("전략 R_비용전", [r["R_gross"] for r in rows]))
    out.append(describe("기준선 ① 069500", [r["B1"] for r in rows]))
    out.append(describe("기준선 ② 비용후(거래일)", [r["B2_net"] for r in traded]))
    res = {"days": len(days), "rows": len(rows), "traded": len(traded)}
    reg1 = ols([r["B1"] for r in rows], [r["R_net"] for r in rows])
    out += fmt_reg("[주] ① R_비용후 ~ 069500", reg1)
    out.append(f"    판정(①, 시장 대비): {verdict(reg1)}")
    out += fmt_reg("[설명] ① R_비용전 ~ 069500", ols([r["B1"] for r in rows], [r["R_gross"] for r in rows]))
    out += fmt_reg("[설명] ① 수수료 2배", ols([r["B1"] for r in rows], [r["R_net_2x"] for r in rows]))
    if max_n > 0:
        out += fmt_reg(f"[설명] ① 배정 예산 대리 분모(최대 투입금 {max_n:,.0f}원)",
                       ols([r["B1"] for r in rows], [(r["pnl_gross"] - r["cost"]) / max_n for r in rows]))
    out += fmt_reg("[민감도] ① 거래일만", ols([r["B1"] for r in traded], [r["R_net"] for r in traded]))
    reg2 = ols([r["B2_net"] for r in traded], [r["R_net"] for r in traded])
    out += fmt_reg("[주] ② R_비용후 ~ 같은 ETF 시가→종가(비용후)", reg2)
    out.append(f"    판정(②, 같은 ETF 종일 보유 대비 타이밍): {verdict(reg2)}")
    out += fmt_reg("[설명] ② 비용전", ols([r["B2_gross"] for r in traded], [r["R_gross"] for r in traded]))
    pt = paired([r["R_net"] - r["B2_net"] for r in traded])
    if pt:
        out.append(f"  쌍체(β=1 고정) R_비용후 − B2_비용후: n={pt['n']} 평균 {pct(pt['mean'])} t {num(pt['t'], 2)} "
                   f"p {num(pt['p'])} 95%CI [{pct(pt['ci'][0])}, {pct(pt['ci'][1])}]")
    else:
        out.append("  쌍체(β=1 고정): 관측 2개 미만")
    frac = len(traded) / len(rows) if rows else None
    out += need_lines("① (단위: 켜진 날)", reg1, (proxy or {}).get("reg1"))
    out += need_lines("② (단위: 거래일)", reg2, (proxy or {}).get("reg2"), unit="거래일", convert=frac)
    res.update(reg1=reg1, reg2=reg2, verdict1=verdict(reg1), verdict2=verdict(reg2), paired=pt,
               cum=compound([r["R_net"] for r in rows]), cum_b1=compound([r["B1"] for r in rows]))
    return res, rows


def soxl_section(conn, backup, yahoo, out):
    bars = {d: v for (s, d), v in yahoo.items() if s == "SOXL"}
    calendar = sorted(bars)
    anchor, history, post, checks = soxl_inputs(backup, conn)
    split_notes = apply_splits(history + post, anchor, bars)
    out.append("## 무한매수 SOXL — LIVE")
    out.append(f"  앵커({SOXL_ANCHOR_DATE} 종가): 보유 {anchor['qty']}주, 배정 현금 ${anchor['cash']:,.2f} (FireGate seed−totalBuy+totalSell), 평단 {anchor['avg']}")
    out.append(f"  앵커 이후 거래 {len(post)}건 (relink 계획 {sum(t['origin'] == 'relink 계획' for t in post)}, cycle_trade {sum(t['origin'] == 'cycle_trade' for t in post)})")
    out.append(f"  분할: {split_notes or '없음'}")
    shifted, flagged = align_dates(post, bars, calendar)
    out.append(f"  거래일 정렬(앵커 이후): 옮김 {len(shifted)}건, 범위 밖 표시 {len(flagged)}건")
    for day, new, t in shifted:
        out.append(f"    옮김 {day}→{new} {t['side']} {t['qty']} @ {t['price']}")
    for day, t in flagged:
        b = bars.get(day)
        span = f"{b['low']:.2f}~{b['high']:.2f}" if b else "—"
        prev = [d for d in calendar if d < day]
        pb = bars.get(prev[-1]) if prev else None
        pspan = f"{prev[-1]} {pb['low']:.2f}~{pb['high']:.2f}" if pb else "—"
        out.append(f"    범위 밖 {day} {t['side']} {t['qty']} @ {t['price']:.2f} (그날 저가~고가 {span}, 직전 세션 {pspan}) → 원래 날짜 유지")
    days = [d for d in calendar if SOXL_ANCHOR_DATE <= d <= SOXL_END]
    if not days or days[0] != SOXL_ANCHOR_DATE:
        out.append("  앵커 날짜 가격 없음 → SOXL 분석 불가")
        return {}
    net = soxl_path((anchor["cash"], anchor["qty"]), post, bars, days)
    gross = soxl_path((anchor["cash"], anchor["qty"]), post, bars, days, gross=True)
    # checks
    qty_by_day = {p["day"]: p["qty"] for p in net}
    out.append("  브로커 스냅샷 대조 (스냅샷 시각 KST → 마지막 완료 세션의 재구성 보유):")
    mismatch = 0
    for created, broker_qty in snapshots(conn):
        sess = last_complete_session(created, calendar)
        if sess is None or sess < SOXL_ANCHOR_DATE:
            continue
        recon = anchor["qty"] + sum((t["qty"] if t["side"] == "BUY" else -t["qty"]) for t in post if t["date"] <= sess)
        ok = recon == broker_qty
        mismatch += not ok
        out.append(f"    {created} 세션 {sess}: 브로커 {broker_qty} / 재구성 {recon} {'일치' if ok else '불일치'}")
    out.append(f"  수량 판정: {'원장 불일치' if mismatch else '전부 일치'}")
    cash_by_day = {p["day"]: p["cash"] for p in net}
    c = cash_by_day.get("2026-11-24")
    if checks["plan_final_cash"] is not None and c is not None:
        out.append(f"  현금 대조 11-24 뒤: FireGate 계획 최종 ${checks['plan_final_cash']:,.2f} / 재구성 ${c:,.2f} (차이 ${c - checks['plan_final_cash']:+,.2f}); 계획 최종 보유 {checks['plan_final_qty']} / 재구성 {qty_by_day.get('2026-11-24')}")
    for created, remaining in sell_messages(conn):
        if created < RELINK_AT:  # earlier messages came from the pre-relink local ledger
            continue
        sess = last_complete_session(created, calendar)
        c = cash_by_day.get(sess)
        if c is not None and sess > SOXL_ANCHOR_DATE:
            out.append(f"  현금 대조 {created} 매도 메시지 '재투입 가능금' ${remaining:,.2f} / 재구성(세션 {sess}) ${c:,.2f} (차이 ${c - remaining:+,.2f})")
    out.append("  일별 (USD):")
    out.append("    날짜        보유   현금        종가      평가액       r_비용후(배정)  r_투입금   SOXL")
    for p in net:
        out.append(f"    {p['day']}  {p['qty']:>4}  {p['cash']:>10,.2f}  {p['close']:>8.2f}  {p['equity']:>10,.2f}  "
                   f"{pct(p.get('r_equity')):>12}  {pct(p.get('r_deployed')):>9}  {pct(p.get('r_soxl')):>9}")
    obs = [p for p in net[1:] if p.get("r_equity") is not None]
    gobs = [p for p in gross[1:] if p.get("r_equity") is not None]
    x = [p["r_soxl"] for p in obs]
    reg = ols(x, [p["r_equity"] for p in obs])
    out.append(describe("전략 r_비용후(배정 예산)", [p["r_equity"] for p in obs]))
    out.append(describe("SOXL 보유", x))
    out.append(f"  사이클 손익(시드 대비, 비용후): 앵커 평가액 ${net[0]['equity']:,.2f} → {days[-1]} ${net[-1]['equity']:,.2f}; "
               f"시드 ${anchor['seed']:,.0f} 대비 {pct(net[-1]['equity'] / anchor['seed'] - 1, 2)}")
    out += fmt_reg("[주] r_비용후(배정 예산) ~ SOXL", reg)
    out.append(f"    판정(SOXL 보유 대비): {verdict(reg)}")
    out += fmt_reg("[설명] 비용전", ols([p["r_soxl"] for p in gobs], [p["r_equity"] for p in gobs]))
    dep = [p for p in obs if p.get("r_deployed") is not None]
    out += fmt_reg("[설명] 실제 투입금 분모", ols([p["r_soxl"] for p in dep], [p["r_deployed"] for p in dep]))
    out += need_lines("(단위: 미국 거래일)", reg, unit="거래일")
    realized = realized_window(anchor, post, days)
    out.append(f"  기간 실현손익(이동평균, 비용후) ${realized:,.2f} → 양도세 줄: {'해당(기간 말 1회 차감 필요)' if realized > 0 else '해당 없음(실현손익 ≤ 0)'}")
    # sensitivity: full window
    full_days = [d for d in calendar if history and history[0]["date"] <= d <= SOXL_END]
    align_dates(history, bars, calendar)
    start = full_days[0]
    hist_in = [t for t in history if t["date"] > start]
    first = [t for t in history if t["date"] == start]
    cash0 = anchor["seed"] - sum(t["qty"] * t["price"] + t["commission"] for t in first if t["side"] == "BUY") \
        + sum(t["qty"] * t["price"] - t["commission"] for t in first if t["side"] == "SELL")
    qty0 = sum(t["qty"] if t["side"] == "BUY" else -t["qty"] for t in first)
    full_txs = hist_in + post
    probe = soxl_path((cash0, qty0), [t for t in hist_in if t["date"] <= SOXL_ANCHOR_DATE], bars,
                      [d for d in full_days if d <= SOXL_ANCHOR_DATE])
    led_cash, led_qty = probe[-1]["cash"], probe[-1]["qty"]
    full = soxl_path((cash0, qty0), full_txs, bars, full_days, flows={SOXL_ANCHOR_DATE: (anchor["cash"], anchor["qty"])})
    fobs = [p for p in full[1:] if p.get("r_equity") is not None]
    out.append(f"  [민감도] 전체 기간 {full_days[0]}~{full_days[-1]}: 원장 누적 {SOXL_ANCHOR_DATE} 보유 {led_qty}주·현금 ${led_cash:,.2f} → 앵커로 맞추는 자금 흐름 "
               f"${full[[p['day'] for p in full].index(SOXL_ANCHOR_DATE)]['flow']:+,.2f} (손익 아님). 원장 신뢰도 낮음")
    freg = ols([p["r_soxl"] for p in fobs], [p["r_equity"] for p in fobs])
    out += fmt_reg("[민감도] 전체 기간 r_비용후 ~ SOXL", freg)
    out.append(f"    (참고 판정, 대표 판정 아님): {verdict(freg)}")
    return {"reg": reg, "verdict": verdict(reg), "n": len(obs), "freg": freg, "net": net, "days": days, "bars": bars,
            "cum": compound([p["r_equity"] for p in obs]), "cum_soxl": compound(x)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live-db", default=str(DATA / "live" / "trading.db"))
    parser.add_argument("--paper-db", default=str(DATA / "paper" / "trading.db"))
    parser.add_argument("--live-verification", default=str(DATA / "live" / "trade_verification"))
    parser.add_argument("--paper-verification", default=str(DATA / "paper" / "trade_verification"))
    parser.add_argument("--ks-archive", default=str(DATA / "paper" / "daytrade" / "ks_minute_archive"))
    parser.add_argument("--relink-backup", default=str(DATA / "reconciliation-audits" / "soxl-relink-20261127-A-20261127-220938-backup.json"))
    parser.add_argument("--yahoo-csv", default=str(DEFAULT_YAHOO))
    args = parser.parse_args(argv)

    out = ["# 엣지 vs 베타 — 실행 결과 (study.py, PREREG d86fc01)", ""]
    yahoo = load_yahoo(args.yahoo_csv)
    archive = load_archive(args.ks_archive)
    prices, subs = merge_ks_prices(archive, yahoo)
    calendar = sorted(d for (s, d) in prices if s == "069500")
    out.append("## 가격 데이터")
    out.append(f"  보관본(KIS 1분봉) 날짜 {len({d for (_, d) in archive})}개: {min(d for (_, d) in archive)}~{max(d for (_, d) in archive)}")
    out.append(f"  Yahoo 행 {len(yahoo)} (종목 {sorted({s for (s, _) in yahoo})})")
    out.append(f"  보관본↔Yahoo 0.5% 초과 차이로 Yahoo 대체: {len(subs)}건")
    for (sym, day), a, y in sorted(subs):
        out.append(f"    {day} {sym}: 보관본 시가 {a['open']:,.0f} 종가 {a['close']:,.0f} ({a.get('span')}) / Yahoo 시가 {y['open']:,.0f} 종가 {y['close']:,.0f}")
    out.append(f"  KRX 거래일(069500 기준) {calendar[0]}~{calendar[-1]} {len(calendar)}일")
    out.append("")

    live, paper = open_ro(args.live_db), open_ro(args.paper_db)
    out_paper, out_live = [], []
    paper_res, paper_rows = ks_section("PAPER", paper, args.paper_verification, prices, calendar, out_paper)
    live_res, live_rows = ks_section("LIVE", live, args.live_verification, prices, calendar, out_live,
                                     proxy={"reg1": paper_res.get("reg1"), "reg2": paper_res.get("reg2")})
    out += out_live + [""] + out_paper + [""]
    # Outside the plan (added after seeing the price substitutions): closes from the
    # KIS archive wherever it has them, opens as pre-registered. Explanatory only.
    alt = {key: ({**val, "close": archive[key]["close"], "source": val["source"] + "+보관본종가"} if key in archive else val)
           for key, val in prices.items()}
    out.append("## [계획 밖 점검] 종가를 KIS 보관본으로 바꾼 경우 (시가는 사전 규칙 그대로, 판정에 쓰지 않음)")
    for mode, conn, vdir in (("PAPER", paper, args.paper_verification), ("LIVE", live, args.live_verification)):
        scratch = []
        res, rows = ks_section(mode, conn, vdir, alt, calendar, scratch)
        out.append(f"  {mode}: 전략 누적 {pct(res['cum'], 2)}, 069500 누적 {pct(res['cum_b1'], 2)}")
        out += fmt_reg(f"{mode} ① R_비용후 ~ 069500", res["reg1"])
        out += fmt_reg(f"{mode} ② R_비용후 ~ 같은 ETF 시가→종가", res["reg2"])
        if res["paired"]:
            p = res["paired"]
            out.append(f"  {mode} 쌍체 R−B2: 평균 {pct(p['mean'])} p {num(p['p'])}")
    out.append("")
    backup = json.load(open(args.relink_backup, encoding="utf-8"))
    soxl = soxl_section(live, backup, yahoo, out)
    out.append("")
    out.append("## 대표 판정 요약")
    out.append(f"  국내 LIVE: ① {live_res['verdict1']} (n={live_res['rows']}), ② {live_res['verdict2']} (거래일 {live_res['traded']})")
    out.append(f"  국내 PAPER: ① {paper_res['verdict1']} (n={paper_res['rows']}), ② {paper_res['verdict2']} (거래일 {paper_res['traded']})")
    if soxl:
        out.append(f"  SOXL LIVE: {soxl['verdict']} (n={soxl['n']})")
    out.append("")
    out.append("## 사용한 가격 (국내: 시가/종가/출처, 표본 날짜와 전 거래일)")
    used = set()
    for rows in (live_rows, paper_rows):
        for r in rows:
            i = calendar.index(r["day"])
            for d in (r["day"], calendar[i - 1]):
                used.add(("069500", d))
                for p in r["parts"]:
                    used.add((p["symbol"], d))
    for sym, day in sorted(used, key=lambda k: (k[1], k[0])):
        p = prices.get((sym, day))
        if p:
            out.append(f"  {day} {sym} 시가 {p['open']:,.0f} 종가 {p['close']:,.0f} {p['source']}")
    if soxl:
        out.append("## 사용한 가격 (SOXL 주 분석 기간, Yahoo 일봉)")
        for d in soxl["days"]:
            b = soxl["bars"][d]
            out.append(f"  {d} 시가 {b['open']:.2f} 고가 {b['high']:.2f} 저가 {b['low']:.2f} 종가 {b['close']:.2f}")
    text = mask("\n".join(out)) + "\n"
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
