"""단타 일일 목표 익절 후 재시작 연구 (PREREG.md 참고).

읽기 전용. 실행:
python -X utf8 research/2026-12/daytrade-daily-target-restart/study.py > research/2026-12/daytrade-daily-target-restart/results.txt
"""
import collections
import datetime as dt
import glob
import hashlib
import importlib.util
import json
import os
import statistics
import io
import contextlib

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("s1", os.path.join(HERE, "..", "daytrade-daily-target", "study.py"))
s1 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s1)
DATA = s1.DATA
XS = s1.XS
ARCH = os.path.join(DATA, "paper", "daytrade", "ks_minute_archive")
PAIRS = {"122630": ("BULL", "069500"), "233740": ("BULL", "229200"),
         "114800": ("BEAR", "069500"), "252670": ("BEAR", "069500"), "251340": ("BEAR", "229200")}
MOVE, STOP, COOL = 1.0, 1.5, 10
START, END, FLAT = 9 * 60 + 30, 14 * 60 + 30, 15 * 60 + 10
BUDGET = 3_000_000.0
FEE = 0.0010


def hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def ks_cost(price, qty):
    return price * qty * FEE + (0.5 if price < 2000 else 2.5) * qty


# ====================================================================== A. 반납 패턴 (실제 거래)
def lane_days(lane, drop_carry):
    market = lane["market"]
    fills = s1.load_fills(lane)
    eps, bad = s1.build_episodes(fills, market)
    sessions = sorted(set(s1.session_of(f["ts"], market) for f in fills))
    by_day = collections.defaultdict(list)
    for ep in eps:
        by_day[ep["session"]].append(ep)
    out = []
    for day in sessions:
        reasons = set(bad.get(day, set()))
        if drop_carry:
            reasons.discard("세션 넘김 보유")
        deps = by_day.get(day, [])
        if reasons or not deps:
            continue
        if market == "KS":
            path, have = s1.ks_path(day)
            if set(e["sym"] for e in deps) - have:
                continue
        else:
            path = s1.us_path()
        held, fresh = s1.coverage(deps, path, market)
        if held == 0 or fresh / held < 0.9:
            continue
        out.append((day, deps, path))
    return out


def giveback_table(name, lane, drop_carry, case_day=None):
    market, unit, budget = lane["market"], lane["unit"], lane["budget"]
    days = lane_days(lane, drop_carry)
    print(f"\n--- {name} | 판정 가능 {len(days)}일 | 예산 {budget:,.0f}{'원' if unit == '원' else ' USD'}")
    if not days:
        return []
    print(f"{'날짜':<11}{'고점시각':>8}{'고점%':>8}{'최종%':>8}{'반납(고점-최종)':>18}  벌었다가 떨어짐")
    fade = 0
    hits = []
    for day, deps, path in days:
        grid = s1.grid_for(deps)
        series = [(t, s1.pnl_at(deps, t, path, market)) for t in grid]
        series = [(t, v) for t, v in series if v is not None]
        final = s1.full(deps, market)[0]
        pt, pv = max(series, key=lambda x: x[1]) if series else (None, 0.0)
        flag = pv >= budget * 0.005 and final <= pv * 0.5
        fade += flag
        print(f"{day:<11}{pt.strftime('%H:%M') if pt else '-':>8}{pv / budget * 100:>+7.2f}%{final / budget * 100:>+7.2f}%{s1.fmt(pv - final, unit):>18}  {'예' if flag else ''}")
        for x in XS:
            tgt = budget * x / 100
            th = next((t for t, v in series if v >= tgt), None)
            if th is None:
                continue
            locked = s1.close_out(deps, th, path, market, th)[0]
            orig = s1.full(deps, market, cutoff=th)[0]
            hits.append((x, day, th, locked, orig))
        if case_day and day == case_day:
            print(f"  [사례 {day}] 15분 간격 일중 손익(예산 대비):")
            row = []
            for t, v in series:
                if t.minute % 15 == 0:
                    row.append(f"{t.strftime('%H:%M')} {v / budget * 100:+.2f}%")
            print("   ", " | ".join(row))
            for ep in deps:
                fl = ", ".join(f"{f['ts'].strftime('%H:%M:%S')} {f['side']} {f['qty']}@{f['price']:g}" for f in ep["fills"])
                print(f"    {ep['sym']} {ep['name']}: {fl} → 순손익 {s1.fmt(s1.ep_state(ep, None, market, upto_all=True)[3], unit)}")
    print(f"벌었다가 떨어진 날(고점 ≥ +0.5%, 최종 ≤ 고점의 50%): {fade}/{len(days)}일")
    print("X별 도달 뒤 반납 (확정 = 도달 시 정리, 원래 = 같은 포지션 실제 최종, 반납 = 확정 − 원래):")
    for x in XS:
        hx = [h for h in hits if h[0] == x]
        if not hx:
            print(f"  X={x:g}%: 도달 0일")
            continue
        items = ", ".join(f"{d} {th.strftime('%H:%M')} 확정 {s1.fmt(lk, unit)} 원래 {s1.fmt(og, unit)} 반납 {s1.fmt(lk - og, unit)}" for _x, d, th, lk, og in hx)
        gave = sum(1 for h in hx if h[3] - h[4] > 0)
        print(f"  X={x:g}%: 도달 {len(hx)}일, 반납한 날 {gave}일, 반납 합 {s1.fmt(sum(h[3] - h[4] for h in hx), unit)} | {items}")
    return hits


# ====================================================================== B. 재생 엔진
def load_day(day):
    fp = os.path.join(ARCH, f"{day}.json")
    with open(fp, encoding="utf-8") as fh:
        bars = json.load(fh)["bars"]
    out = {}
    for sym, rows in bars.items():
        cpv = cv = 0.0
        d = {}
        for b in rows:
            m = int(b["time"][:2]) * 60 + int(b["time"][3:5])
            vol = max(int(b.get("volume") or 0), 1)
            cpv += float(b["close"]) * vol
            cv += vol
            d[m] = {"open": float(b["open"]), "close": float(b["close"]), "vwap": cpv / cv}
        out[sym] = d
    return out


def closed_bar(pbars, mm):
    cm = mm if mm % 5 == 4 else (mm // 5) * 5 - 1
    lo = (cm // 5) * 5
    for k in range(cm, lo - 1, -1):
        if k in pbars:
            return pbars[k]
    return None


def replay_day(day, bars, notional, rule, x):
    """rule: base, R1, R1n, R2, R3. Returns dict with pnl, trades, tps."""
    minutes = sorted(bars["069500"])
    opens = {s: bars[s][min(bars[s])]["open"] for s in ("069500", "229200") if bars.get(s)}
    st = {s: {"qty": 0, "avg": 0.0, "bc": 0.0, "entered": False, "stopped": False, "last_exit": -999, "entry_min": None, "post": False}
          for s in PAIRS}
    realized = 0.0
    trades = []
    pending = []  # (sym, "BUY"/"SELL", reason)
    seg_base = 0.0
    locked_total = 0.0
    tps = 0
    tp_fill_pending = False
    halted = False
    allowed = {"BULL", "BEAR"}
    after_tp = False
    tgt = BUDGET * x / 100.0 if x else None
    last_closed_side = None

    def px(sym, m, key):
        b = bars[sym].get(m)
        return b[key] if b else None

    for i, mm in enumerate(minutes):
        # 1) fills at this bar's open
        if pending:
            for sym, side, reason in pending:
                p = px(sym, mm, "open")
                if p is None:
                    continue
                s = st[sym]
                if side == "BUY" and s["qty"] == 0:
                    q = int(notional // p)
                    if q <= 0:
                        continue
                    s.update(qty=q, avg=p, bc=ks_cost(p, q) / q, entered=True, entry_min=mm, post=after_tp)
                elif side == "SELL" and s["qty"] > 0:
                    q = s["qty"]
                    pnl = (p - s["avg"]) * q - s["bc"] * q - ks_cost(p, q)
                    realized += pnl
                    trades.append({"sym": sym, "entry": s["entry_min"], "exit": mm, "pnl": pnl, "post": s["post"], "reason": reason})
                    last_closed_side = PAIRS[sym][0]
                    s.update(qty=0, avg=0.0, bc=0.0, last_exit=mm, stopped=s["stopped"] or reason == "stop")
            pending = []
            if tp_fill_pending:
                locked_total += realized - seg_base
                seg_base = realized
                tp_fill_pending = False
        # 2) evaluate at this bar's close
        day_pnl = realized + sum((px(s, mm, "close") or v["avg"]) * v["qty"] - v["avg"] * v["qty"] for s, v in st.items() if v["qty"] > 0)
        seg = day_pnl - seg_base
        if rule != "base" and not halted and tgt is not None:
            if seg >= tgt:
                held_sides = collections.Counter()
                for s, v in st.items():
                    if v["qty"] > 0:
                        held_sides[PAIRS[s][0]] += v["qty"] * v["avg"]
                        pending.append((s, "SELL", "tp"))
                tps += 1
                after_tp = True
                tp_fill_pending = True
                if rule in ("R1", "R2"):
                    for v in st.values():
                        v["entered"] = False
                        v["stopped"] = False
                    allowed = {"BULL", "BEAR"}
                elif rule == "R3":
                    main = held_sides.most_common(1)[0][0] if held_sides else last_closed_side
                    opp = {"BULL": "BEAR", "BEAR": "BULL"}.get(main)
                    allowed = {opp} if opp else {"BULL", "BEAR"}
                    for s, v in st.items():
                        if PAIRS[s][0] in allowed:
                            v["entered"] = False
                            v["stopped"] = False
                continue
            if rule == "R2" and tps > 0 and locked_total > 0 and seg <= -0.5 * locked_total:
                for s, v in st.items():
                    if v["qty"] > 0:
                        pending.append((s, "SELL", "guard"))
                halted = True
                continue
        # exits
        for s, v in st.items():
            if v["qty"] <= 0:
                continue
            side, proxy = PAIRS[s]
            c = px(s, mm, "close")
            reason = None
            if c is not None and c <= v["avg"] * (1 - STOP / 100):
                reason = "stop"
            else:
                cb = closed_bar(bars[proxy], mm)
                if cb is not None:
                    below = cb["close"] < cb["vwap"]
                    if (side == "BULL" and below) or (side == "BEAR" and not below):
                        reason = "reversal"
            if reason is None and mm >= FLAT:
                reason = "close"
            if reason:
                pending.append((s, "SELL", reason))
        # entries
        if halted or not (START <= mm <= END):
            continue
        for s, v in st.items():
            if v["qty"] > 0 or any(p[0] == s for p in pending):
                continue
            side, proxy = PAIRS[s]
            if after_tp and rule == "R3" and side not in allowed:
                continue
            if v["entered"] or v["stopped"] or mm - v["last_exit"] < COOL:
                continue
            cb = closed_bar(bars[proxy], mm)
            eb = bars[s].get(mm)
            if cb is None or eb is None or proxy not in opens:
                continue
            move = (cb["close"] / opens[proxy] - 1) * 100
            below = cb["close"] < cb["vwap"]
            trend = (not below and move >= MOVE) if side == "BULL" else (below and move <= -MOVE)
            if trend and eb["close"] > eb["vwap"]:
                pending.append((s, "BUY", "entry"))
    # leftover: flat at last close
    last = minutes[-1]
    for s, v in st.items():
        if v["qty"] > 0:
            p = px(s, last, "close") or v["avg"]
            q = v["qty"]
            pnl = (p - v["avg"]) * q - v["bc"] * q - ks_cost(p, q)
            realized += pnl
            trades.append({"sym": s, "entry": v["entry_min"], "exit": last, "pnl": pnl, "post": v["post"], "reason": "eod"})
    return {"pnl": realized, "trades": trades, "tps": tps, "halted": halted}


def replay_path(day, bars, notional):
    """Baseline replay intraday P&L path for give-back stats."""
    res = replay_day(day, bars, notional, "base", None)
    path = []
    for mm in sorted(bars["069500"]):
        v = 0.0
        for t in res["trades"]:
            if t["exit"] <= mm:
                v += t["pnl"]
        path.append((mm, v))
    return res, path


def fidelity(days_bars, notional):
    import sqlite3
    out = {}
    for label, db, since in (("LIVE", "live/trading.db", "2026-12-01 12:34:05"), ("PAPER", "paper/trading.db", "")):
        p = os.path.join(DATA, db).replace("\\", "/")
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        rows = con.execute("select created, symbol, raw_response from trade_log where event_type like 'DT_KS_BUY%' and action='BUY' and filled_qty>0 order by created").fetchall()
        con.close()
        actual = []
        for ts, sym, raw in rows:
            try:
                sid = json.loads(raw or "{}").get("strategy_id")
            except Exception:
                sid = None
            if sid != "paper_regime_trend" or sym not in PAIRS or ts < since:
                continue
            d = ts[:10]
            if d not in days_bars:
                continue
            t = dt.datetime.fromisoformat(ts[:19])
            actual.append((d, sym, t.hour * 60 + t.minute))
        rep = []
        for d in sorted(days_bars):
            if since and d < since[:10]:
                continue
            res = replay_day(d, days_bars[d], notional, "base", None)
            for tr in res["trades"]:
                em = tr["entry"]
                if since and d == since[:10] and em < int(since[11:13]) * 60 + int(since[14:16]):
                    continue
                rep.append((d, tr["sym"], em))
        used = set()
        match = 0
        detail = []
        for a in actual:
            k = next((j for j, r in enumerate(rep) if j not in used and r[0] == a[0] and r[1] == a[1] and abs(r[2] - a[2]) <= 10), None)
            if k is not None:
                used.add(k)
                match += 1
            else:
                near = [r for r in rep if r[0] == a[0] and r[1] == a[1]]
                detail.append(f"{a[0]} {a[1]} 실제 {hm(a[2])} 재생 {','.join(hm(r[2]) for r in near) or '없음'}")
        extra = [f"{r[0]} {r[1]} {hm(r[2])}" for j, r in enumerate(rep) if j not in used]
        out[label] = (match, len(actual), len(rep), detail, extra)
    return out


def mdd(vals):
    return s1.mdd(vals)


def main():
    with open(os.path.join(HERE, "PREREG.md"), "rb") as fh:
        print("PREREG sha256:", hashlib.sha256(fh.read()).hexdigest())
    print("data:", DATA, "| run:", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    LIVE_KS, PAPER_KS, PAPER_US = s1.LANES
    print("\n" + "=" * 78 + "\nA. 반납 패턴 (실제 거래, 기술 통계)")
    giveback_table("LIVE KS (PREREG 범위)", LIVE_KS, False, case_day="2026-12-10")
    giveback_table("PAPER KS (PREREG 범위)", PAPER_KS, False, case_day="2026-12-10")
    giveback_table("[계획 밖 기준] PAPER KS 세션 넘김 에피소드만 제외", PAPER_KS, True)
    giveback_table("[계획 밖 기준] PAPER US 세션 넘김 에피소드만 제외 (관측 시세 로그)", PAPER_US, True)

    # ---------------- B
    print("\n" + "=" * 78 + "\nB. 재생 엔진 (paper_regime_trend 규칙, 보관 1분봉)")
    import sqlite3
    p = os.path.join(DATA, "live/trading.db").replace("\\", "/")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    notionals = [r[0] * r[1] for r in con.execute("select filled_price, filled_qty from trade_log where event_type='DT_KS_BUY1' and filled_qty>0")]
    con.close()
    notional = statistics.median(notionals)
    days = sorted(f[:-5] for f in os.listdir(ARCH) if f.endswith(".json"))
    days_bars = {}
    for d in days:
        b = load_day(d)
        if all(b.get(s) for s in list(PAIRS) + ["069500", "229200"]):
            days_bars[d] = b
    print(f"재생 일수 {len(days_bars)}일 ({min(days_bars)} ~ {max(days_bars)}), 1회 진입 금액 N = {notional:,.0f}원 (LIVE 매수 {len(notionals)}건 중앙값), 예산 {BUDGET:,.0f}원")
    fid = fidelity(days_bars, notional)
    for label, (m, na, nr, detail, extra) in fid.items():
        print(f"충실도 {label}: 실제 진입 {na}건 중 일치 {m}건 ({(m / na * 100 if na else 0):.0f}%), 같은 기간 재생 진입 {nr}건")
        for d in detail:
            print("   불일치(실제):", d)
        print("   재생에만 있음:", "; ".join(extra) if extra else "없음")
    live_fid = fid["LIVE"][0] / fid["LIVE"][1] if fid["LIVE"][1] else 0.0

    # give-back on replay baseline
    print("\n재생 기준의 반납 패턴 (청산 기준 실현 손익 경로가 아니라 일중 평가 손익):")
    dlist = sorted(days_bars)
    fade = 0
    for d in dlist:
        res = replay_day(d, days_bars[d], notional, "base", None)
        # intraday mark path
        bars = days_bars[d]
        path = []
        for mm in sorted(bars["069500"]):
            v = 0.0
            for t in res["trades"]:
                if t["exit"] <= mm:
                    v += t["pnl"]
                elif t["entry"] is not None and t["entry"] <= mm:
                    b = bars[t["sym"]].get(mm)
                    eb = bars[t["sym"]].get(t["entry"])
                    if b and eb:
                        q = int(notional // eb["open"])
                        v += (b["close"] - eb["open"]) * q
            path.append((mm, v))
        pm, pv = max(path, key=lambda z: z[1])
        flag = pv >= BUDGET * 0.005 and res["pnl"] <= pv * 0.5
        fade += flag
        print(f"  {d} 고점 {hm(pm)} {pv / BUDGET * 100:+.2f}% 최종 {res['pnl'] / BUDGET * 100:+.2f}% 반납 {pv - res['pnl']:+,.0f}원 {'벌었다가 떨어짐' if flag else ''} | 거래 " +
              ", ".join(f"{t['sym']} {hm(t['entry'])}-{hm(t['exit'])} {t['pnl']:+,.0f}({t['reason']})" for t in res["trades"]))
    print(f"  벌었다가 떨어진 날: {fade}/{len(dlist)}일")

    half = len(dlist) // 2
    base = {d: replay_day(d, days_bars[d], notional, "base", None) for d in dlist}
    bvals = [base[d]["pnl"] for d in dlist]
    btr = [t for d in dlist for t in base[d]["trades"]]

    def summarize(label, vals, trs, extra=""):
        sd = statistics.pstdev(vals) if len(vals) > 1 else 0.0
        h1, h2 = sum(vals[:half]), sum(vals[half:])
        print(f"{label:<12}{sum(vals):>+12,.0f}{sum(vals) / BUDGET * 100:>+7.2f}%{statistics.mean(vals):>+10,.0f}{statistics.median(vals):>+10,.0f}{sd:>10,.0f}{min(vals):>+10,.0f}{max(vals):>+10,.0f}{mdd(vals):>+10,.0f}{sum(v > 0 for v in vals):>4}/{len(vals):<3}{h1:>+11,.0f}{h2:>+11,.0f}  {extra}")

    print(f"\n{'규칙':<12}{'총손익':>12}{'예산%':>8}{'평균':>10}{'중앙':>10}{'표준편차':>10}{'최소':>10}{'최대':>10}{'MDD':>10}{'승일':>8}{'앞절반':>11}{'뒤절반':>11}  익절·익절뒤매매")
    summarize("기준", bvals, btr, f"거래 {len(btr)}건 승 {sum(t['pnl'] > 0 for t in btr)}")
    verdict = collections.defaultdict(list)
    bt, bm = sum(bvals), mdd(bvals)
    bh1, bh2 = sum(bvals[:half]), sum(bvals[half:])
    for x in XS:
        for rule in ("R1", "R1n", "R2", "R3"):
            res = {d: replay_day(d, days_bars[d], notional, rule, x) for d in dlist}
            vals = [res[d]["pnl"] for d in dlist]
            trs = [t for d in dlist for t in res[d]["trades"]]
            post = [t for t in trs if t["post"]]
            hitd = sum(1 for d in dlist if res[d]["tps"] > 0)
            ntp = sum(res[d]["tps"] for d in dlist)
            extra = (f"도달 {hitd}일·익절 {ntp}회 | 익절뒤 거래 {len(post)}건 승 {sum(t['pnl'] > 0 for t in post)} 합 {sum(t['pnl'] for t in post):+,.0f}원"
                     + (f" | 보호선 정지 {sum(1 for d in dlist if res[d]['halted'])}일" if rule == "R2" else ""))
            summarize(f"{rule} {x:g}%", vals, trs, extra)
            h1, h2 = sum(vals[:half]), sum(vals[half:])
            verdict[rule].append((x, sum(vals), mdd(vals), hitd, h1, h2))
            if rule == "R1" and hitd:
                print("    R1 일별 차이:", ", ".join(f"{d} {res[d]['pnl'] - base[d]['pnl']:+,.0f}" for d in dlist if res[d]["tps"] > 0))
        print()
    print("판정 (PREREG 통과 기준):")
    print(f"  충실도(LIVE 일치율) {live_fid:.0%} {'≥' if live_fid >= 0.7 else '<'} 70%")
    for rule in ("R1", "R2", "R3", "R1n"):
        rs = verdict[rule]
        hit_ok = [r for r in rs if r[3] >= 5]
        better = [r for r in rs if r[1] > bt + 1e-9 and r[2] >= bm - 1e-9]
        stable = [r for r in better if r[4] >= bh1 - 1e-9 and r[5] >= bh2 - 1e-9]
        if len(dlist) < 20 or live_fid < 0.7:
            v = "보류(" + ("재생 일수 부족" if len(dlist) < 20 else "재현 불충분") + ")"
        elif not hit_ok:
            v = "보류(목표 도달 5일 이상인 X 없음)"
        elif len(better) >= 4 and len(stable) >= 3:
            v = "PAPER 시험 권장"
        else:
            v = "비권장"
        print(f"  {rule}: 도달≥5일 X {len(hit_ok)}/5 [{', '.join(f'{r[0]:g}%' for r in hit_ok)}], 기준보다 총손익 크고 MDD 안 나쁜 X {len(better)}/5, 그중 앞·뒤 절반 모두 기준 이상 {len(stable)} → {v}{' (참고용 변형)' if rule == 'R1n' else ''}")

    # ---------------- C
    print("\n" + "=" * 78 + "\nC. 런타임 로그 점검 (실제 도달일, 도달 시각 이후, 방향 ETF)")
    for lane, pat in ((LIVE_KS, "live/daytrade/*/runtime_log_history/ks-{d}.jsonl"), (PAPER_KS, "paper/daytrade/runtime_log_history/ks-{d}.jsonl")):
        with contextlib.redirect_stdout(io.StringIO()):
            hits = giveback_table("", lane, False)
        seen = set()
        for x, d, th, _lk, _og in sorted(hits, key=lambda h: (h[1], h[2])):
            if (d, th) in seen:
                continue
            seen.add((d, th))
            cnt = collections.Counter()
            files = glob.glob(os.path.join(DATA, pat.format(d=d)))
            for fp in files:
                with open(fp, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        sym = r.get("symbol")
                        if sym not in PAIRS or s1.parse_ts(r["timestamp"]) < th:
                            continue
                        msg = str(r.get("message", ""))
                        side = PAIRS[sym][0]
                        act = str((r.get("meta") or {}).get("action", "") or "")
                        if "진입 시간 외" in msg:
                            cnt[(sym, side, "진입 시간 외")] += 1
                        elif act.startswith("BUY") or "상승 추세 진입 ·" in msg or "하락 추세 진입 ·" in msg:
                            cnt[(sym, side, "BUY 판단")] += 1
                        elif "방향 추세 보유 중" in msg:
                            cnt[(sym, side, "보유 중")] += 1
                        elif "오늘 이미 진입했던 종목" in msg:
                            cnt[(sym, side, "오늘 이미 진입(차단)")] += 1
                        elif "미체결 주문" in msg:
                            cnt[(sym, side, "미체결(차단)")] += 1
                        elif "시장 방향 대기" in msg:
                            cnt[(sym, side, "방향 대기")] += 1
            print(f"  {lane['name']} {d} {th.strftime('%H:%M')} 이후 (X={x:g}% 첫 도달): " +
                  ("; ".join(f"{k[0]}({k[1]}) {k[2]} {v}" for k, v in sorted(cnt.items())) or "로그 없음"))


def hybrid_r1():
    """계획 밖: 실제 거래로 본 R1의 하한. 도달 시 열린 포지션만 정리하고, 도달 뒤 실제로 시작된 거래는 그대로 둔다.
    익절 때문에 새로 생겼을 진입(이력 초기화로 풀리는 재진입)은 넣지 않는다. 재시작 뒤 목표 재도달도 보지 않는다."""
    print("\n" + "=" * 78 + "\nD. [계획 밖] 실제 거래 기준 R1 하한 (도달 시 보유분만 정리, 도달 뒤 실제 거래는 유지)")
    LIVE_KS, PAPER_KS, PAPER_US = s1.LANES
    for name, lane, dc in (("LIVE KS", LIVE_KS, False), ("PAPER KS", PAPER_KS, False),
                           ("PAPER KS 세션넘김 제외", PAPER_KS, True), ("PAPER US 세션넘김 제외", PAPER_US, True)):
        market, unit, budget = lane["market"], lane["unit"], lane["budget"]
        days = lane_days(lane, dc)
        if not days:
            continue
        base = {d: s1.full(deps, market)[0] for d, deps, _p in days}
        parts = []
        for x in XS:
            tot = 0.0
            diffs = []
            for d, deps, path in days:
                tgt = budget * x / 100
                th = None
                for t in s1.grid_for(deps):
                    v = s1.pnl_at(deps, t, path, market)
                    if v is not None and v >= tgt:
                        th = t
                        break
                if th is None:
                    tot += base[d]
                    continue
                locked = s1.close_out(deps, th, path, market, th)[0]
                later = sum(s1.ep_state(ep, None, market, upto_all=True)[3] for ep in deps if ep["start"] > th)
                v = locked + later
                tot += v
                diffs.append(f"{d} {s1.fmt(v - base[d], unit)}")
            parts.append(f"X={x:g}% {s1.fmt(tot, unit)} [{', '.join(diffs) or '도달 없음'}]")
        print(f"  {name} ({len(days)}일) 기준 {s1.fmt(sum(base.values()), unit)} | " + " | ".join(parts))


if __name__ == "__main__":
    main()
    hybrid_r1()
