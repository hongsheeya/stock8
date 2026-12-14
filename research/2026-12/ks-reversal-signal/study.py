"""국장 방향 ETF 전환 신호 연구 (PREREG.md 참고). 읽기 전용.
python -X utf8 research/2026-12/ks-reversal-signal/study.py > research/2026-12/ks-reversal-signal/results.txt
"""
import collections
import datetime as dt
import hashlib
import json
import os
import random
import statistics

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("STOCK8_DATA", r"C:\Users\giguk\stock8\data")
ARCH = os.path.join(DATA, "paper", "daytrade", "ks_minute_archive")
IDX = ("069500", "229200")
PAIRS = {"122630": ("BULL", "069500"), "233740": ("BULL", "229200"),
         "114800": ("BEAR", "069500"), "252670": ("BEAR", "069500"), "251340": ("BEAR", "229200")}
OTHER = {"069500": "229200", "229200": "069500"}
START, END, FLAT = 9 * 60 + 30, 14 * 60 + 30, 15 * 60 + 10
STOP, MOVE, COOL = 1.5, 1.0, 10
N = 405_445.0
BUDGET = 3_000_000.0
SEEN = {"2026-12-08", "2026-12-10"}
XS = [0.5, 1.0, 1.5, 2.0, 3.0]


def hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def cost(price, qty, fee):
    return price * qty * fee + (0.5 if price < 2000 else 2.5) * qty


# ------------------------------------------------------------------ data
def load_day(day):
    with open(os.path.join(ARCH, f"{day}.json"), encoding="utf-8") as fh:
        raw = json.load(fh)["bars"]
    out = {}
    for sym, rows in raw.items():
        cpv = cv = 0.0
        d = {}
        for b in rows:
            m = int(b["time"][:2]) * 60 + int(b["time"][3:5])
            vol = max(int(b.get("volume") or 0), 1)
            cpv += float(b["close"]) * vol
            cv += vol
            d[m] = {"open": float(b["open"]), "high": float(b["high"]), "low": float(b["low"]),
                    "close": float(b["close"]), "vol": vol, "vwap": cpv / cv}
        out[sym] = d
    return out


def closed_minute(mm):
    return mm if mm % 5 == 4 else (mm // 5) * 5 - 1


def buckets_upto(bars, cm):
    """Closed 5-minute buckets whose last minute ≤ cm."""
    bk = collections.OrderedDict()
    for m in sorted(bars):
        if m > cm:
            break
        b = m // 5
        r = bars[m]
        if b not in bk:
            bk[b] = {"high": r["high"], "low": r["low"], "close": r["close"], "vwap": r["vwap"], "vol": r["vol"], "last": m}
        else:
            x = bk[b]
            x["high"] = max(x["high"], r["high"]); x["low"] = min(x["low"], r["low"])
            x["close"] = r["close"]; x["vwap"] = r["vwap"]; x["vol"] += r["vol"]; x["last"] = m
    return list(bk.values())


class IndexView:
    """Per-minute closed-bucket state of one index for one day (cached)."""

    def __init__(self, bars):
        self.bars = bars
        self.open = bars[min(bars)]["open"]
        self.cache = {}

    def at(self, mm):
        cm = closed_minute(mm)
        if cm in self.cache:
            return self.cache[cm]
        bk = buckets_upto(self.bars, cm)
        if not bk:
            self.cache[cm] = None
            return None
        last = bk[-1]
        hi_i = max(range(len(bk)), key=lambda i: bk[i]["high"])
        lo_i = min(range(len(bk)), key=lambda i: bk[i]["low"])
        bull_seen = any(b["close"] >= b["vwap"] and (b["close"] / self.open - 1) * 100 >= MOVE for b in bk)
        bear_seen = any(b["close"] < b["vwap"] and (b["close"] / self.open - 1) * 100 <= -MOVE for b in bk)
        prev_vol = [b["vol"] for b in bk[:-1]]
        v = {"bk": bk, "C": last["close"], "V": last["vwap"], "H": bk[hi_i]["high"], "L": bk[lo_i]["low"],
             "H_min": bk[hi_i]["last"], "L_min": bk[lo_i]["last"], "O": self.open,
             "bull_seen": bull_seen, "bear_seen": bear_seen,
             "vol_ratio": (last["vol"] / statistics.mean(prev_vol)) if prev_vol else 0.0}
        self.cache[cm] = v
        return v


# ------------------------------------------------------------------ signals
def sig_fn(family, p):
    """Returns f(view, other_view, side) -> bool. side BEAR = 하락 전환(인버스 진입)."""
    def s1(v, o, side):
        if side == "BEAR":
            return v["H"] / v["O"] - 1 >= p["u"] / 100 and (v["H"] - v["C"]) / v["H"] >= p["k"] / 100 and v["C"] < v["V"]
        return v["L"] / v["O"] - 1 <= -p["u"] / 100 and (v["C"] - v["L"]) / v["L"] >= p["k"] / 100 and v["C"] >= v["V"]

    def s2(v, o, side):
        bk = v["bk"]
        n = p["n"]
        if len(bk) < n + 1:
            return False
        tail = bk[-(n + 1):]
        if side == "BEAR":
            ok = all(tail[i + 1]["high"] < tail[i]["high"] and tail[i + 1]["low"] < tail[i]["low"] for i in range(n))
            return ok and v["H"] / v["O"] - 1 >= p["u"] / 100 and v["C"] < v["V"]
        ok = all(tail[i + 1]["high"] > tail[i]["high"] and tail[i + 1]["low"] > tail[i]["low"] for i in range(n))
        return ok and v["L"] / v["O"] - 1 <= -p["u"] / 100 and v["C"] >= v["V"]

    def s3(v, o, side):
        mv = (v["C"] / v["O"] - 1) * 100
        if side == "BEAR":
            return v["bull_seen"] and v["C"] < v["V"] and mv <= -p["m"]
        return v["bear_seen"] and v["C"] >= v["V"] and mv >= p["m"]

    base = {"S1": s1, "S2": s2, "S3": s3}[family]
    filt = p.get("filter")
    if not filt:
        return base

    def f(v, o, side):
        if not base(v, o, side):
            return False
        if filt == "F_vol":
            return v["vol_ratio"] >= 1.5
        if o is None:
            return False
        return (o["C"] < o["V"]) if side == "BEAR" else (o["C"] >= o["V"])
    return f


GRID = ([("S1", {"k": k, "u": u}) for k in (0.5, 0.8, 1.2) for u in (0.5, 1.0)]
        + [("S2", {"n": n, "u": u}) for n in (2, 3) for u in (0.5, 1.0)]
        + [("S3", {"m": m}) for m in (0.0, 0.3, 0.6, 1.0)])


def label(fam, p):
    core = ",".join(f"{k}={v}" for k, v in p.items() if k != "filter")
    return f"{fam}({core})" + (f"+{p['filter']}" if p.get("filter") else "")


# ------------------------------------------------------------------ single-trade simulator
def run_trade(day_bars, views, sym, entry_signal_min, fee):
    """Buy at next open after entry_signal_min, exit by engine rules. Returns dict or None."""
    side, proxy = PAIRS[sym]
    e = day_bars[sym]
    mins = sorted(e)
    nxt = [m for m in mins if m > entry_signal_min]
    if not nxt:
        return None
    em = nxt[0]
    ep = e[em]["open"]
    q = int(N // ep)
    if q <= 0:
        return None
    pv = views[proxy]
    exit_m, exit_p, why = None, None, None
    for m in mins:
        if m < em:
            continue
        c = e[m]["close"]
        reason = None
        if c <= ep * (1 - STOP / 100):
            reason = "stop"
        else:
            v = pv.at(m)
            if v is not None and m >= em:
                below = v["C"] < v["V"]
                if (side == "BULL" and below) or (side == "BEAR" and not below):
                    reason = "reversal"
        if reason is None and m >= FLAT:
            reason = "close"
        if reason:
            later = [k for k in mins if k > m]
            if later:
                exit_m, exit_p = later[0], e[later[0]]["open"]
            else:
                exit_m, exit_p = m, c
            why = reason
            break
    if exit_m is None:
        exit_m = mins[-1]; exit_p = e[exit_m]["close"]; why = "eod"
    pnl = (exit_p - ep) * q - cost(ep, q, fee) - cost(exit_p, q, fee)
    return {"sym": sym, "entry": em, "exit": exit_m, "pnl": pnl, "ret": pnl / (ep * q) * 100, "why": why}


def signal_trades(days, data, fn, fee, with_timing=False):
    trades = []
    for d in days:
        bars, views = data[d]
        for sym, (side, proxy) in PAIRS.items():
            pv = views[proxy]
            ov = views[OTHER[proxy]]
            for mm in sorted(bars[proxy]):
                if not (START <= mm <= END):
                    continue
                v = pv.at(mm)
                if v is None:
                    continue
                if fn(v, ov.at(mm), side):
                    t = run_trade(bars, views, sym, mm, fee)
                    if t:
                        t.update(day=d, sig=mm, side=side)
                        if with_timing:
                            ext_m = v["H_min"] if side == "BEAR" else v["L_min"]
                            ext = v["H"] if side == "BEAR" else v["L"]
                            dist = (v["C"] / ext - 1) * 100
                            after = [b for m2, b in bars[proxy].items() if m2 > mm]
                            if side == "BEAR":
                                far = min([b["low"] for b in after] + [v["C"]])
                                total = ext - far
                                done = (ext - v["C"]) / total if total > 0 else 1.0
                            else:
                                far = max([b["high"] for b in after] + [v["C"]])
                                total = far - ext
                                done = (v["C"] - ext) / total if total > 0 else 1.0
                            t.update(lag=mm - ext_m, dist=dist, done=done)
                        trades.append(t)
                    break
    return trades


def stats(trades):
    if not trades:
        return {"n": 0, "days": 0, "win": 0, "mean": 0.0, "total": 0.0, "mdd": 0.0}
    tr = sorted(trades, key=lambda t: (t["day"], t["entry"]))
    cum = peak = worst = 0.0
    for t in tr:
        cum += t["pnl"]; peak = max(peak, cum); worst = min(worst, cum - peak)
    return {"n": len(tr), "days": len(set(t["day"] for t in tr)), "win": sum(t["pnl"] > 0 for t in tr),
            "mean": statistics.mean(t["ret"] for t in tr), "total": sum(t["pnl"] for t in tr), "mdd": worst}


def fmt_stats(s):
    if s["n"] == 0:
        return "거래 0"
    return (f"{s['days']:>2}일 {s['n']:>3}건 승 {s['win']:>2}/{s['n']:<3} 평균 {s['mean']:+.3f}% "
            f"총 {s['total']:>+9,.0f}원 MDD {s['mdd']:>+9,.0f}원")


def random_baseline(trades, data, fee, rng, mode):
    """mode R0: any minute 09:30-14:30; R0v: minutes where the index is on the trade's side of VWAP."""
    means = []
    for _ in range(200):
        rets = []
        for t in trades:
            bars, views = data[t["day"]]
            side, proxy = PAIRS[t["sym"]]
            cand = [m for m in sorted(bars[proxy]) if START <= m <= END]
            if mode == "R0v":
                pv = views[proxy]
                cand = [m for m in cand if pv.at(m) is not None and ((pv.at(m)["C"] < pv.at(m)["V"]) == (side == "BEAR"))]
            if not cand:
                continue
            r = run_trade(bars, views, t["sym"], rng.choice(cand), fee)
            if r:
                rets.append(r["ret"])
        if rets:
            means.append(statistics.mean(rets))
    means.sort()
    return statistics.mean(means), means[int(len(means) * 0.8)]


def time_matched(trades, days, data, fee):
    out = []
    for t in trades:
        for d in days:
            if d == t["day"]:
                continue
            bars, views = data[d]
            r = run_trade(bars, views, t["sym"], t["sig"], fee)
            if r:
                out.append(r)
    if not out:
        return 0.0, 0.0
    mean = statistics.mean(r["ret"] for r in out)
    # scale to the same number of trades as the signal for a comparable total
    return mean, statistics.mean(r["pnl"] for r in out) * len(trades)


# ------------------------------------------------------------------ engine replay with extra entry (R1 combination)
def replay(day, data, rule, x, extra=None, extra_mode=None, fee=0.001):
    bars, views = data[day]
    minutes = sorted(bars["069500"])
    st = {s: {"qty": 0, "avg": 0.0, "bc": 0.0, "entered": False, "stopped": False, "last_exit": -999, "post": False} for s in PAIRS}
    realized, seg_base, pending, after_tp, tp_fill = 0.0, 0.0, [], False, False
    tgt = BUDGET * x / 100 if x else None
    for mm in minutes:
        if pending:
            for sym, sd, reason in pending:
                b = bars[sym].get(mm)
                if b is None:
                    continue
                p = b["open"]; s = st[sym]
                if sd == "BUY" and s["qty"] == 0:
                    q = int(N // p)
                    if q > 0:
                        s.update(qty=q, avg=p, bc=cost(p, q, fee) / q, entered=True, post=after_tp)
                elif sd == "SELL" and s["qty"] > 0:
                    q = s["qty"]
                    realized += (p - s["avg"]) * q - s["bc"] * q - cost(p, q, fee)
                    s.update(qty=0, avg=0.0, bc=0.0, last_exit=mm, stopped=s["stopped"] or reason == "stop")
            pending = []
            if tp_fill:
                seg_base = realized; tp_fill = False
        unreal = sum((bars[s][mm]["close"] if mm in bars[s] else v["avg"]) * v["qty"] - v["avg"] * v["qty"] for s, v in st.items() if v["qty"] > 0)
        if rule in ("R1", "R1+S") and tgt is not None and realized + unreal - seg_base >= tgt:
            for s, v in st.items():
                if v["qty"] > 0:
                    pending.append((s, "SELL", "tp"))
                v["entered"] = False; v["stopped"] = False
            after_tp = True; tp_fill = True
            continue
        for s, v in st.items():
            if v["qty"] <= 0:
                continue
            side, proxy = PAIRS[s]
            c = bars[s].get(mm, {}).get("close")
            reason = None
            if c is not None and c <= v["avg"] * (1 - STOP / 100):
                reason = "stop"
            else:
                iv = views[proxy].at(mm)
                if iv is not None:
                    below = iv["C"] < iv["V"]
                    if (side == "BULL" and below) or (side == "BEAR" and not below):
                        reason = "reversal"
            if reason is None and mm >= FLAT:
                reason = "close"
            if reason:
                pending.append((s, "SELL", reason))
        if not (START <= mm <= END):
            continue
        for s, v in st.items():
            if v["qty"] > 0 or any(p[0] == s for p in pending) or v["entered"] or v["stopped"] or mm - v["last_exit"] < COOL:
                continue
            side, proxy = PAIRS[s]
            iv = views[proxy].at(mm)
            eb = bars[s].get(mm)
            if iv is None or eb is None:
                continue
            move = (iv["C"] / iv["O"] - 1) * 100
            below = iv["C"] < iv["V"]
            trend = (not below and move >= MOVE) if side == "BULL" else (below and move <= -MOVE)
            go = trend and eb["close"] > eb["vwap"]
            if not go and extra is not None:
                allow = extra_mode == "all" or (extra_mode == "after_tp" and after_tp)
                if allow and extra(iv, views[OTHER[proxy]].at(mm), side):
                    go = True
            if go:
                pending.append((s, "BUY", "entry"))
    last = minutes[-1]
    for s, v in st.items():
        if v["qty"] > 0:
            p = bars[s].get(last, {}).get("close", v["avg"])
            realized += (p - v["avg"]) * v["qty"] - v["bc"] * v["qty"] - cost(p, v["qty"], fee)
    return realized


def mdd(vals):
    cum = peak = worst = 0.0
    for v in vals:
        cum += v; peak = max(peak, cum); worst = min(worst, cum - peak)
    return worst


def main():
    with open(os.path.join(HERE, "PREREG.md"), "rb") as fh:
        print("PREREG sha256:", hashlib.sha256(fh.read()).hexdigest())
    print("data:", DATA, "| run:", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    days = sorted(f[:-5] for f in os.listdir(ARCH) if f.endswith(".json"))
    data = {}
    for d in days:
        b = load_day(d)
        if all(b.get(s) for s in list(PAIRS) + list(IDX)):
            data[d] = (b, {i: IndexView(b[i]) for i in IDX})
    days = sorted(data)
    train, test = days[:15], days[15:]
    print(f"일수 {len(days)} | 학습 {train[0]}~{train[-1]} ({len(train)}일) | 검증 {test[0]}~{test[-1]} ({len(test)}일) | 이미 본 날 {sorted(SEEN)}")

    print("\n== 신호 격자 (0.10% 비용)  [학습] | [검증] | 검증 중 12-08·12-10 거래")
    results = {}
    for fam, p in GRID:
        fn = sig_fn(fam, p)
        tr = signal_trades(train, data, fn, 0.001)
        te = signal_trades(test, data, fn, 0.001)
        results[(fam, tuple(sorted(p.items())))] = (tr, te)
        seen = [t for t in te if t["day"] in SEEN]
        print(f"{label(fam, p):<22} 학습 {fmt_stats(stats(tr))} | 검증 {fmt_stats(stats(te))} | 본 날 {len(seen)}건 {sum(t['pnl'] for t in seen):+,.0f}원")

    # selection
    chosen = {}
    for fam in ("S1", "S2", "S3"):
        best = None
        for (f, pk), (tr, te) in results.items():
            if f != fam:
                continue
            s = stats(tr)
            if s["n"] >= 5 and (best is None or s["total"] > best[1]["total"]):
                best = (dict(pk), s)
        if best:
            chosen[fam] = best[0]
    print("\n학습 선택:", {f: label(f, p) for f, p in chosen.items()})
    if chosen:
        bf = max(chosen, key=lambda f: stats(results[(f, tuple(sorted(chosen[f].items())))][0])["total"])
        best4 = None
        for filt in ("F_vol", "F_both"):
            p = dict(chosen[bf], filter=filt)
            fn = sig_fn(bf, p)
            tr = signal_trades(train, data, fn, 0.001)
            te = signal_trades(test, data, fn, 0.001)
            results[(bf, tuple(sorted(p.items())))] = (tr, te)
            s = stats(tr)
            print(f"{label(bf, p):<30} 학습 {fmt_stats(s)} | 검증 {fmt_stats(stats(te))}")
            if s["n"] >= 5 and (best4 is None or s["total"] > best4[1]["total"]):
                best4 = (p, s)
        if best4:
            chosen["S4"] = best4[0]
    cand = None
    for f, p in chosen.items():
        fam = "S" + f[1] if f != "S4" else bf
        key = (fam, tuple(sorted(p.items())))
        s = stats(results[key][0])
        if cand is None or s["total"] > cand[2]["total"]:
            cand = (fam, p, s)
    print("\n== 선택된 신호의 학습·검증과 기준 비교")
    rng = random.Random(20261211)
    for f, p in chosen.items():
        fam = bf if f == "S4" else f
        tr, te = results[(fam, tuple(sorted(p.items())))]
        for nm, tt, dd in (("학습", tr, train), ("검증", te, test)):
            s = stats(tt)
            if s["n"] == 0:
                print(f"  {f} {label(fam, p)} {nm}: 거래 0")
                continue
            r0m, r0p = random_baseline(tt, data, 0.001, rng, "R0")
            rvm, rvp = random_baseline(tt, data, 0.001, rng, "R0v")
            tm_mean, tm_total = time_matched(tt, dd, data, 0.001)
            s2 = stats(signal_trades(dd, data, sig_fn(fam, p), 0.002))
            print(f"  {f} {label(fam, p)} {nm}: {fmt_stats(s)} | R0 평균 {r0m:+.3f}% (80분위 {r0p:+.3f}) | R0v 평균 {rvm:+.3f}% (80분위 {rvp:+.3f}) | "
                  f"R0t 평균 {tm_mean:+.3f}% 총(건수 맞춤) {tm_total:+,.0f}원 | 0.20% 비용 총 {s2['total']:+,.0f}원")
    # timing
    print("\n== 신호 시점 (선택된 신호, 전체 22일)")
    for f, p in chosen.items():
        fam = bf if f == "S4" else f
        tt = signal_trades(days, data, sig_fn(fam, p), 0.001, with_timing=True)
        if not tt:
            continue
        for side in ("BEAR", "BULL"):
            ts = [t for t in tt if t["side"] == side]
            if not ts:
                continue
            print(f"  {f} {label(fam, p)} {'하락 전환(인버스)' if side == 'BEAR' else '상승 전환(레버리지)'} {len(ts)}건: "
                  f"고점/저점 뒤 분 중앙 {statistics.median(t['lag'] for t in ts):.0f}분, 거리 중앙 {statistics.median(t['dist'] for t in ts):+.2f}%, "
                  f"이미 지나간 몫 중앙 {statistics.median(t['done'] for t in ts):.0%}")
        for t in sorted(tt, key=lambda t: (t["day"], t["sig"])):
            mark = " *본 날" if t["day"] in SEEN else ""
            print(f"    {t['day']} {t['sym']} 신호 {hm(t['sig'])} 극점 뒤 {t['lag']}분 {t['dist']:+.2f}% 지나간 몫 {t['done']:.0%} → {hm(t['entry'])}-{hm(t['exit'])} {t['why']} {t['pnl']:+,.0f}원{mark}")

    # verdict
    print("\n== 판정 (PREREG 통과 기준)")
    if cand is None or cand[2]["total"] <= 0:
        print(f"  최종 후보 없음 (학습 총손익 최대 {cand[2]['total'] if cand else 0:+,.0f}원 ≤ 0) → 비권장")
        ref = cand
    else:
        fam, p, s = cand
        te = results[(fam, tuple(sorted(p.items())))][1]
        st_ = stats(te)
        rvm, rvp = random_baseline(te, data, 0.001, random.Random(20261211), "R0v") if te else (0, 0)
        tm_mean, tm_total = time_matched(te, test, data, 0.001) if te else (0, 0)
        s2 = stats(signal_trades(test, data, sig_fn(fam, p), 0.002))
        c = [st_["n"] >= 8, st_["mean"] > 0, st_["mean"] > rvm and st_["mean"] > rvp, st_["total"] > tm_total, s2["total"] > 0]
        names = ["검증 ≥ 8건", "검증 평균 > 0", "R0v 평균·80분위 초과", "R0t 총손익 초과", "0.20% 비용 총손익 > 0"]
        for nm, ok in zip(names, c):
            print(f"  {nm}: {'통과' if ok else '실패'}")
        v = "보류(검증 거래 부족)" if not c[0] else ("PAPER 시험 권장" if all(c) else "비권장")
        print(f"  최종 후보 {label(fam, p)} → {v}")
        ref = cand
    # R1 combination
    print("\n== R1과 묶기 (기술 통계)")
    if ref is None:
        print("  신호 없음")
        return
    if cand is None or cand[2]["total"] <= 0:
        # PREREG: 후보가 없으면 S1~S3 중 학습 1위 신호로 참고 표
        f0 = max((f for f in ("S1", "S2", "S3") if f in chosen),
                 key=lambda f: stats(results[(f, tuple(sorted(chosen[f].items())))][0])["total"])
        ref = (f0, chosen[f0], None)
    combos = [ref] + [("[계획 밖] " + f, chosen[f], None) for f in ("S1", "S2", "S3") if f in chosen and f != ref[0]]
    for fam, p, _s in combos:
        r1_table(fam, p, data, train, test, days)


def r1_table(fam, p, data, train, test, days):
    tag = fam.startswith("[")
    fam = fam.replace("[계획 밖] ", "")
    fn = sig_fn(fam, p)
    print(f"  신호: {'[계획 밖] ' if tag else ''}{label(fam, p)}")
    for nm, dd in (("학습", train), ("검증", test), ("전체", days)):
        base = [replay(d, data, "base", None) for d in dd]
        line = [f"기준 {sum(base):+,.0f}(MDD {mdd(base):+,.0f})"]
        bs = [replay(d, data, "base", None, fn, "all") for d in dd]
        line.append(f"기준+S {sum(bs):+,.0f}(MDD {mdd(bs):+,.0f})")
        for x in XS:
            r1 = [replay(d, data, "R1", x) for d in dd]
            r1s = [replay(d, data, "R1+S", x, fn, "after_tp") for d in dd]
            line.append(f"X={x:g}% R1 {sum(r1):+,.0f} / R1+S {sum(r1s):+,.0f}(MDD {mdd(r1s):+,.0f})")
        print(f"  {nm}({len(dd)}일): " + " | ".join(line))


if __name__ == "__main__":
    main()
