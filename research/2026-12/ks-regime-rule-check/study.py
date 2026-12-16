"""국장 방향추세 단타 승률 점검 (PREREG.md 참고). 읽기 전용.
python -X utf8 research/2026-12/ks-regime-rule-check/study.py > research/2026-12/ks-regime-rule-check/results.txt
"""
import collections
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import random
import sqlite3
import statistics

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("STOCK8_DATA", r"C:\Users\giguk\stock8\data")
spec = importlib.util.spec_from_file_location("rs", os.path.join(HERE, "..", "ks-reversal-signal", "study.py"))
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)
ARCH = rs.ARCH
PAIRS = rs.PAIRS
LEV = {"122630", "233740"}
INV = {"114800", "252670", "251340"}
RT = 0.10  # % round-trip cost, as in the October backtests
EXP_WIN, EXP_MEAN = 0.46, 0.377
REF_WIN, REF_MEAN = 0.51, 0.416
TODAY = "2026-12-14"


# ------------------------------------------------------------------ stats helpers
def fisher_two_sided(a, b, c, d):
    """2x2 [[a,b],[c,d]] two-sided Fisher exact p."""
    n1, n2, k = a + b, c + d, a + c
    n = n1 + n2

    def p(x):
        return math.comb(n1, x) * math.comb(n2, k - x) / math.comb(n, k)
    lo, hi = max(0, k - n2), min(k, n1)
    p0 = p(a)
    return min(1.0, sum(p(x) for x in range(lo, hi + 1) if p(x) <= p0 * (1 + 1e-9)))


def binom_two_sided(k, n, q):
    def p(x):
        return math.comb(n, x) * q ** x * (1 - q) ** (n - x)
    p0 = p(k)
    return min(1.0, sum(p(x) for x in range(n + 1) if p(x) <= p0 * (1 + 1e-9)))


def boot_ci(vals, rng, reps=10000):
    if len(vals) < 2:
        return (float("nan"), float("nan"))
    ms = sorted(statistics.mean(rng.choice(vals) for _ in vals) for _ in range(reps))
    return ms[int(reps * 0.025)], ms[int(reps * 0.975)]


def boot_diff_ci(a, b, rng, reps=10000):
    if len(a) < 2 or len(b) < 2:
        return (float("nan"), float("nan"))
    ds = sorted(statistics.mean(rng.choice(b) for _ in b) - statistics.mean(rng.choice(a) for _ in a) for _ in range(reps))
    return ds[int(reps * 0.025)], ds[int(reps * 0.975)]


def summary(trs):
    if not trs:
        return None
    rets = [t["net"] for t in trs]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    aw = statistics.mean(wins) if wins else 0.0
    al = statistics.mean(losses) if losses else 0.0
    by_day = collections.defaultdict(float)
    cum = peak = worst = 0.0
    for t in sorted(trs, key=lambda t: t["exit"]):
        cum += t["krw"]; peak = max(peak, cum); worst = min(worst, cum - peak)
        by_day[t["day"]] += t["krw"]
    return {"n": len(trs), "win": len(wins), "wr": len(wins) / len(trs), "aw": aw, "al": al,
            "pf": (aw / abs(al)) if al else float("inf"), "mean": statistics.mean(rets),
            "krw": sum(t["krw"] for t in trs), "mdd": worst, "days": by_day}


def line(label, s):
    if s is None:
        return f"{label:<34} 거래 0"
    dv = list(s["days"].values())
    return (f"{label:<34} {s['n']:>3}건 승 {s['win']:>2} ({s['wr']:.0%}) 평균이익 {s['aw']:+.2f}% 평균손실 {s['al']:+.2f}% "
            f"손익비 {s['pf']:.2f} 거래당 {s['mean']:+.3f}% 총 {s['krw']:>+11,.0f}원 MDD {s['mdd']:>+10,.0f}원 "
            f"| {len(dv)}일 일평균 {statistics.mean(dv):+,.0f} 최소 {min(dv):+,.0f} 최대 {max(dv):+,.0f}")


# ------------------------------------------------------------------ actual round trips
def load_round_trips(lane, until=None):
    """`until`(YYYY-MM-DD)이 있으면 그날까지의 체결만 본다.
    다른 날 매수로 열린 잔량이 남은 채 새 매수가 오면 그 잔량은 버리고 새 왕복으로 센다.
    (12-16 수정: 전에는 잔량에 새 매수를 이어 붙여 그 종목 이후 거래가 모두 빠졌다. PAPER 122630·114800)"""
    path = os.path.join(DATA, lane, "trading.db").replace("\\", "/")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = con.execute("select created, symbol, action, filled_price, filled_qty, raw_response, event_type from trade_log "
                       "where event_type like 'DT_KS%' and action in ('BUY','SELL') and filled_qty > 0 order by created").fetchall()
    con.close()
    pos = collections.defaultdict(lambda: None)
    trips, anomalies = [], collections.Counter()
    for created, sym, act, price, qty, raw, ev in rows:
        if until and created[:10] > until:
            continue
        j = json.loads(raw or "{}")
        ts = dt.datetime.fromisoformat(created[:19])
        cur = pos[sym]
        if act == "BUY":
            if cur is not None and cur["entry"].date() != ts.date():
                anomalies["이전 세션 잔량 버림"] += 1
                cur = pos[sym] = None
            if cur is None:
                cur = pos[sym] = {"sym": sym, "strategy": j.get("strategy_id") or "?", "name": j.get("name", ""),
                                  "qty": 0, "cost": 0.0, "proceeds": 0.0, "sold": 0, "entry": ts, "entry_px": float(price),
                                  "booked": 0.0, "exit_ev": "", "exit_reason": ""}
            cur["qty"] += int(qty)
            cur["cost"] += float(price) * int(qty)
        else:
            if cur is None:
                anomalies["매수 기록 없는 매도"] += 1
                continue
            cur["qty"] -= int(qty)
            cur["proceeds"] += float(price) * int(qty)
            cur["booked"] += float(((j.get("runtime") or {}).get("realized")) or 0)
            cur["exit_ev"] = ev
            cur["exit_reason"] = str((j.get("runtime") or {}).get("reason", ""))
            if cur["qty"] < 0:
                anomalies["음수 보유"] += 1
                pos[sym] = None
                continue
            if cur["qty"] == 0:
                cur["exit"] = ts
                pos[sym] = None
                if cur["entry"].date() != ts.date():
                    anomalies["세션 넘김"] += 1
                    continue
                gross = (cur["proceeds"] - cur["cost"]) / cur["cost"] * 100
                net = gross - RT
                trips.append({"lane": lane.upper(), "sym": sym, "strategy": cur["strategy"], "name": cur["name"],
                              "side": "레버리지" if sym in LEV else ("인버스" if sym in INV else "개별주"),
                              "entry": cur["entry"], "exit": ts, "day": ts.strftime("%Y-%m-%d"), "entry_px": cur["entry_px"],
                              "gross": gross, "net": net, "krw": net / 100 * cur["cost"], "cost": cur["cost"],
                              "gross_krw": cur["proceeds"] - cur["cost"], "booked": cur["booked"],
                              "exit_ev": cur["exit_ev"], "exit_reason": cur["exit_reason"]})
    for sym, cur in pos.items():
        if cur is not None:
            anomalies["미청산" + (" (오늘 장중)" if cur["entry"].strftime("%Y-%m-%d") == TODAY else "")] += 1
    return trips, anomalies


# ------------------------------------------------------------------ replay A / B
RULE_A = {"move": 1.0, "exit": "vwap", "stop": 1.5, "start": 9 * 60 + 30, "gap_skip": 0.0, "bull_start": None, "max_move": 0.0}
RULE_B = {"move": 0.5, "exit": "open", "stop": 2.5, "start": 10 * 60, "gap_skip": 1.0, "bull_start": 9 * 60 + 15, "max_move": 2.5}
END, FLAT, COOL = 14 * 60 + 30, 15 * 60 + 10, 10


def replay_day(bars, views, rule, prev_close):
    minutes = sorted(bars["069500"])
    st = {s: {"qty": 0, "avg": 0.0, "bc": 0.0, "entered": False, "stopped": False, "last_exit": -999, "entry_m": None} for s in PAIRS}
    pending, trades = [], []
    gaps = {}
    for idx in ("069500", "229200"):
        pc = prev_close.get(idx)
        gaps[idx] = (views[idx].open / pc - 1) * 100 if pc else None
    for mm in minutes:
        if pending:
            for sym, sd, reason in pending:
                b = bars[sym].get(mm)
                if b is None:
                    continue
                p = b["open"]; s = st[sym]
                if sd == "BUY" and s["qty"] == 0:
                    q = int(rs.N // p)
                    if q > 0:
                        s.update(qty=q, avg=p, bc=rs.cost(p, q, 0.0005) / q, entered=True, entry_m=mm)
                elif sd == "SELL" and s["qty"] > 0:
                    q = s["qty"]
                    pnl = (p - s["avg"]) * q - s["bc"] * q - rs.cost(p, q, 0.0005)
                    trades.append({"sym": sym, "entry_m": s["entry_m"], "exit_m": mm, "entry_px": s["avg"], "exit_px": p,
                                   "net": (p / s["avg"] - 1) * 100 - RT, "krw": pnl, "why": reason})
                    s.update(qty=0, avg=0.0, bc=0.0, last_exit=mm, stopped=s["stopped"] or reason == "stop")
            pending = []
        for s, v in st.items():
            if v["qty"] <= 0:
                continue
            side, proxy = PAIRS[s]
            c = bars[s].get(mm, {}).get("close")
            reason = None
            if c is not None and c <= v["avg"] * (1 - rule["stop"] / 100):
                reason = "stop"
            else:
                iv = views[proxy].at(mm)
                if iv is not None:
                    if rule["exit"] == "vwap":
                        below = iv["C"] < iv["V"]
                        rev = below if side == "BULL" else not below
                    else:
                        mv = iv["C"] / iv["O"] - 1
                        rev = mv < 0 if side == "BULL" else mv > 0
                    if rev:
                        reason = "reversal"
            if reason is None and mm >= FLAT:
                reason = "close"
            if reason:
                pending.append((s, "SELL", reason))
        for s, v in st.items():
            if v["qty"] > 0 or any(p[0] == s for p in pending) or v["entered"] or v["stopped"] or mm - v["last_exit"] < COOL:
                continue
            side, proxy = PAIRS[s]
            gap = gaps.get(proxy)
            gap_up = rule["gap_skip"] > 0 and gap is not None and gap >= rule["gap_skip"]
            if gap_up and not (rule["bull_start"] and side == "BULL"):
                continue
            start = rule["bull_start"] if (gap_up and side == "BULL") else rule["start"]
            if not (start <= mm <= END):
                continue
            iv = views[proxy].at(mm)
            eb = bars[s].get(mm)
            if iv is None or eb is None:
                continue
            move = (iv["C"] / iv["O"] - 1) * 100
            below = iv["C"] < iv["V"]
            trend = (not below and move >= rule["move"]) if side == "BULL" else (below and move <= -rule["move"])
            if not trend or eb["close"] <= eb["vwap"]:
                continue
            if rule["max_move"] > 0 and abs(move) > rule["max_move"]:
                continue
            pending.append((s, "BUY", "entry"))
    last = minutes[-1]
    for s, v in st.items():
        if v["qty"] > 0:
            p = bars[s].get(last, {}).get("close", v["avg"])
            trades.append({"sym": s, "entry_m": v["entry_m"], "exit_m": last, "entry_px": v["avg"], "exit_px": p,
                           "net": (p / v["avg"] - 1) * 100 - RT, "krw": (p - v["avg"]) * v["qty"] - v["bc"] * v["qty"] - rs.cost(p, v["qty"], 0.0005), "why": "eod"})
    return trades


def hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def main():
    with open(os.path.join(HERE, "PREREG.md"), "rb") as fh:
        print("PREREG sha256:", hashlib.sha256(fh.read().replace(b"\r\n", b"\n")).hexdigest())
    print("data:", DATA, "| run:", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    rng = random.Random(20261214)

    # ---------------- actual
    allt = []
    for lane in ("live", "paper"):
        trs, an = load_round_trips(lane, until=TODAY)
        print(f"\n[{lane.upper()}] 정상 왕복 {len(trs)}건, 제외 {dict(an)}, 기간 {min(t['day'] for t in trs)} ~ {max(t['day'] for t in trs)}")
        g = sum(t["gross_krw"] for t in trs); b = sum(t["booked"] for t in trs)
        print(f"  장부 대조: 체결가 기준 총손익(비용 전) {g:+,.0f}원 vs 장부 runtime.realized 합 {b:+,.0f}원")
        allt += trs

    print("\n== 1. 전략·방향별 (순수익률 = 총 − 0.10%)")
    for lane in ("LIVE", "PAPER"):
        for strat in sorted(set(t["strategy"] for t in allt if t["lane"] == lane)):
            ts = [t for t in allt if t["lane"] == lane and t["strategy"] == strat]
            print(line(f"{lane} {strat}", summary(ts)))
            if strat == "paper_regime_trend":
                for side in ("레버리지", "인버스"):
                    print(line(f"   └ {side}", summary([t for t in ts if t["side"] == side])))

    reg = [t for t in allt if t["strategy"] == "paper_regime_trend"]
    print("\n== 2. 방향추세 기간 비교")
    periods = [("PAPER 앞 11-09~11-30", lambda t: t["lane"] == "PAPER" and t["day"] <= "2026-11-30"),
               ("PAPER 뒤 12-01~12-14", lambda t: t["lane"] == "PAPER" and t["day"] >= "2026-12-01"),
               ("PAPER 12-04 이전(시드 저장 전)", lambda t: t["lane"] == "PAPER" and t["day"] <= "2026-12-04"),
               ("PAPER 12-05 이후", lambda t: t["lane"] == "PAPER" and t["day"] >= "2026-12-05"),
               ("LIVE 12-01~12-14", lambda t: t["lane"] == "LIVE"),
               ("LIVE+PAPER 12-01~", lambda t: t["day"] >= "2026-12-01"),
               ("LIVE+PAPER 전체", lambda t: True)]
    groups = {}
    for nm, f in periods:
        ts = [t for t in reg if f(t)]
        groups[nm] = ts
        print(line(nm, summary(ts)))
    for a, b in (("PAPER 앞 11-09~11-30", "PAPER 뒤 12-01~12-14"), ("PAPER 12-04 이전(시드 저장 전)", "PAPER 12-05 이후")):
        A, B = groups[a], groups[b]
        wa, wb = sum(t["net"] > 0 for t in A), sum(t["net"] > 0 for t in B)
        p = fisher_two_sided(wa, len(A) - wa, wb, len(B) - wb)
        lo, hi = boot_diff_ci([t["net"] for t in A], [t["net"] for t in B], rng)
        print(f"  {a} {wa}/{len(A)} vs {b} {wb}/{len(B)}: 피셔 p = {p:.3f} | 거래당 평균 차이(뒤−앞) 95% 구간 [{lo:+.2f}%, {hi:+.2f}%]")

    print("\n== 3. 10월 기대 대비 (기대 승률 46%·거래당 +0.377%, 참고 51%·+0.416%)")
    verdicts = {}
    for nm in ("LIVE 12-01~12-14", "PAPER 앞 11-09~11-30", "PAPER 뒤 12-01~12-14", "LIVE+PAPER 전체"):
        ts = groups[nm]
        n, k = len(ts), sum(t["net"] > 0 for t in ts)
        p46, p51 = binom_two_sided(k, n, EXP_WIN), binom_two_sided(k, n, REF_WIN)
        lo, hi = boot_ci([t["net"] for t in ts], rng)
        if n < 30 and not (p46 < 0.05 and k / n < EXP_WIN and hi < EXP_MEAN):
            v = "표본 부족"
        elif p46 < 0.05 and k / n < EXP_WIN and hi < EXP_MEAN:
            v = "실제 악화(기대 대비)"
        elif k / n <= EXP_WIN and lo <= EXP_MEAN <= hi:
            v = "설계상 낮은 승률과 구분 안 됨"
        else:
            v = "기대와 다르지 않음"
        verdicts[nm] = v
        print(f"  {nm}: {k}/{n} = {k / n:.0%} | 이항 p(46%) {p46:.3f}, p(51%) {p51:.3f} | 거래당 {statistics.mean(t['net'] for t in ts):+.3f}% 95% 구간 [{lo:+.3f}%, {hi:+.3f}%] → {v}")

    # ---------------- replay
    print("\n== 4. 같은 기간 재생 (보관 1분봉)")
    days = sorted(f[:-5] for f in os.listdir(ARCH) if f.endswith(".json") and f[:-5] < TODAY)
    data = {}
    for d in days:
        b = rs.load_day(d)
        if all(b.get(s) for s in list(PAIRS) + ["069500", "229200"]):
            data[d] = (b, {i: rs.IndexView(b[i]) for i in ("069500", "229200")})
    days = sorted(data)
    prevc, gap_known = {}, 0
    for i, d in enumerate(days):
        pc = {}
        dd = dt.date.fromisoformat(d)
        prev = dd - dt.timedelta(days=3 if dd.weekday() == 0 else 1)
        if prev.isoformat() in data:
            b = data[prev.isoformat()][0]
            for idx in ("069500", "229200"):
                pc[idx] = b[idx][max(b[idx])]["close"]
            gap_known += 1
        prevc[d] = pc
    print(f"재생 {len(days)}일 ({days[0]} ~ {days[-1]}), 전일 종가로 갭 계산 가능 {gap_known}일 (나머지는 갭 없음으로 처리)")
    rep = {}
    for nm, rule in (("A 지금 규칙(기본값)", RULE_A), ("B 10월 규칙", RULE_B)):
        trs = []
        for d in days:
            for t in replay_day(data[d][0], data[d][1], rule, prevc[d]):
                t["day"] = d
                t["exit"] = dt.datetime.fromisoformat(d) + dt.timedelta(minutes=t["exit_m"])
                trs.append(t)
        rep[nm] = trs
        s = summary(trs)
        lo, hi = boot_ci([t["net"] for t in trs], rng)
        print(line(nm, s) + f" | 거래당 95% 구간 [{lo:+.3f}%, {hi:+.3f}%]")
        for side, syms in (("레버리지", LEV), ("인버스", INV)):
            print(line(f"   └ {side}", summary([t for t in trs if t["sym"] in syms])))
        half = days[len(days) // 2]
        print(f"   앞 절반(~{days[len(days) // 2 - 1]}) {sum(t['krw'] for t in trs if t['day'] < half):+,.0f}원 / 뒤 절반 {sum(t['krw'] for t in trs if t['day'] >= half):+,.0f}원")
    for d in days:
        a = sum(t["krw"] for t in rep["A 지금 규칙(기본값)"] if t["day"] == d)
        b = sum(t["krw"] for t in rep["B 10월 규칙"] if t["day"] == d)
        o = data[d][1]
        print(f"   {d} A {a:>+8,.0f} B {b:>+8,.0f} | KOSPI200 시가→종가 {(data[d][0]['069500'][max(data[d][0]['069500'])]['close'] / o['069500'].open - 1) * 100:+.2f}% "
              f"KOSDAQ150 {(data[d][0]['229200'][max(data[d][0]['229200'])]['close'] / o['229200'].open - 1) * 100:+.2f}%"
              + (f" 갭 {(o['069500'].open / prevc[d]['069500'] - 1) * 100:+.2f}%/{(o['229200'].open / prevc[d]['229200'] - 1) * 100:+.2f}%" if prevc[d] else ""))
    trend_days = sum(1 for d in days for idx in ("069500", "229200")
                     if abs(data[d][0][idx][max(data[d][0][idx])]["close"] / data[d][1][idx].open - 1) >= 0.01)
    print(f"   장세: 지수 시가→종가 |등락| ≥ 1%인 지수-일 {trend_days}/{len(days) * 2}")

    # ---------------- fidelity / slippage / stops
    print("\n== 5. 실제 vs 재생 A (같은 날·같은 ETF·진입 10분 이내)")
    A = rep["A 지금 규칙(기본값)"]
    for lane, since in (("LIVE", "2026-12-01 12:34"), ("PAPER", "")):
        act = [t for t in reg if t["lane"] == lane and t["day"] in data and t["entry"].strftime("%Y-%m-%d %H:%M") >= since]
        used, matched = set(), []
        for t in act:
            em = t["entry"].hour * 60 + t["entry"].minute
            k = next((i for i, r in enumerate(A) if i not in used and r["day"] == t["day"] and r["sym"] == t["sym"] and abs(r["entry_m"] - em) <= 10), None)
            if k is not None:
                used.add(k)
                matched.append((t, A[k]))
        same_day = sum(1 for t in act if any(r["day"] == t["day"] and r["sym"] == t["sym"] for r in A))
        print(f"  {lane}: 실제 {len(act)}건 중 10분 이내 일치 {len(matched)}건, 같은 날·ETF {same_day}건")
        if matched:
            lag = [(t["entry"].hour * 60 + t["entry"].minute) - r["entry_m"] for t, r in matched]
            slip = [(t["entry_px"] / r["entry_px"] - 1) * 100 for t, r in matched]
            print(f"    일치 거래 진입 시각 차(실제−재생) 중앙 {statistics.median(lag):+.0f}분, 진입가 차 중앙 {statistics.median(slip):+.3f}% 평균 {statistics.mean(slip):+.3f}%")
            print(f"    일치 거래 순수익률 실제 평균 {statistics.mean(t['net'] for t, r in matched):+.3f}% vs 재생 {statistics.mean(r['net'] for t, r in matched):+.3f}%")
        unmatched = [t for t in act if not any(t is m[0] for m in matched)]
        if unmatched:
            lag2 = []
            for t in unmatched:
                cands = [r for r in A if r["day"] == t["day"] and r["sym"] == t["sym"]]
                if cands:
                    lag2.append((t["entry"].hour * 60 + t["entry"].minute) - cands[0]["entry_m"])
            if lag2:
                print(f"    불일치 중 같은 날·ETF가 재생에 있는 {len(lag2)}건: 실제가 재생보다 늦은 분 중앙 {statistics.median(lag2):+.0f}분")
            print(f"    불일치 실제 거래 평균 순수익률 {statistics.mean(t['net'] for t in unmatched):+.3f}% ({len(unmatched)}건)")
    stops = [t for t in reg if t["exit_ev"].endswith("STOP_LOSS")]
    print(f"\n  실제 손절 {len(stops)}건 순수익률: " + ", ".join(f"{t['lane']} {t['day']} {t['sym']} {t['net']:+.2f}%" for t in stops)
          + f" | 기준 −1.5% − 비용 0.10% = −1.60%")
    print("  실제 방향추세 청산 사유:", dict(collections.Counter(
        ("손절" if t["exit_ev"].endswith("STOP_LOSS") else "VWAP 반전" if "VWAP" in t["exit_reason"] else "장마감" if "장마감" in t["exit_reason"] else "기타(체결 확인 등)") for t in reg)))

    print("\n== 판정 요약")
    for k, v in verdicts.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
