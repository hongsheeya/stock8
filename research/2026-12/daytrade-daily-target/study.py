"""단타 일일 목표 익절 연구 (PREREG.md 참고).

읽기 전용: data/ 아래 SQLite는 mode=ro로 열고, JSON/JSONL은 읽기만 한다.
실행: python -X utf8 research/2026-12/daytrade-daily-target/study.py > research/2026-12/daytrade-daily-target/results.txt
"""
import bisect
import collections
import datetime as dt
import glob
import hashlib
import json
import os
import sqlite3
import statistics

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("STOCK8_DATA", r"C:\Users\giguk\stock8\data")
XS = [0.5, 1.0, 1.5, 2.0, 3.0]
FEE = 0.0010
FRESH = dt.timedelta(minutes=5)
MIN = dt.timedelta(minutes=1)
USD_KRW = 1450.0
ETF_PREFIX = ("KODEX", "TIGER", "KBSTAR", "ACE", "RISE", "SOL", "PLUS", "HANARO", "KOSEF", "ARIRANG")

LANES = [
    {"name": "LIVE KS", "db": "live/trading.db", "prefix": "DT_KS", "market": "KS", "budget": 3_000_000.0, "unit": "원"},
    {"name": "PAPER KS", "db": "paper/trading.db", "prefix": "DT_KS", "market": "KS", "budget": 50_000_000.0, "unit": "원"},
    {"name": "PAPER US", "db": "paper/trading.db", "prefix": "DT_US", "market": "US", "budget": 50_000_000.0 / USD_KRW, "unit": "$"},
]


def parse_ts(s):
    return dt.datetime.fromisoformat(str(s)[:19])


def session_of(ts, market):
    if market == "US":
        return (ts - dt.timedelta(days=1) if ts.hour < 13 else ts).strftime("%Y-%m-%d")
    return ts.strftime("%Y-%m-%d")


def half_tick(price, market, name):
    if market == "US":
        return 0.005
    if str(name or "").upper().startswith(ETF_PREFIX):
        return 0.5 if price < 2000 else 2.5
    for lim, tick in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if price < lim:
            return tick / 2.0
    return 500.0


def side_cost(price, qty, market, name):
    return price * qty * FEE + half_tick(price, market, name) * qty


# ---------------------------------------------------------------- fills / episodes
def load_fills(lane):
    path = os.path.join(DATA, lane["db"]).replace("\\", "/")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = con.execute(
        "select created, symbol, action, filled_price, filled_qty, raw_response from trade_log "
        "where event_type like ? and action in ('BUY','SELL') and filled_qty > 0 order by created",
        (lane["prefix"] + "%",),
    ).fetchall()
    con.close()
    fills = []
    for created, sym, act, price, qty, raw in rows:
        try:
            meta = json.loads(raw or "{}")
        except Exception:
            meta = {}
        fills.append({
            "ts": parse_ts(created), "sym": sym, "side": act, "price": float(price), "qty": int(qty),
            "name": meta.get("name", ""), "booked": float(((meta.get("runtime") or {}).get("realized")) or 0.0),
        })
    return fills


def build_episodes(fills, market):
    pos = collections.defaultdict(int)
    cur = {}
    episodes = []
    bad = collections.defaultdict(set)  # session -> reasons
    for f in fills:
        s = f["sym"]
        if f["side"] == "BUY":
            if pos[s] == 0:
                cur[s] = {"sym": s, "name": f["name"], "fills": []}
            pos[s] += f["qty"]
            cur[s]["fills"].append(f)
        else:
            if pos[s] <= 0 or s not in cur:
                bad[session_of(f["ts"], market)].add("음수 보유(매수 기록 없는 매도)")
                pos[s] = 0
                cur.pop(s, None)
                continue
            cur[s]["fills"].append(f)
            pos[s] -= f["qty"]
            if pos[s] < 0:
                bad[session_of(f["ts"], market)].add("음수 보유(매수 기록 없는 매도)")
                pos[s] = 0
                cur.pop(s)
                continue
            if pos[s] == 0:
                episodes.append(cur.pop(s))
    for s, ep in cur.items():
        bad[session_of(ep["fills"][0]["ts"], market)].add("기간 끝까지 미청산")
    good = []
    for ep in episodes:
        ep["start"] = ep["fills"][0]["ts"]
        ep["end"] = ep["fills"][-1]["ts"]
        s0, s1 = session_of(ep["start"], market), session_of(ep["end"], market)
        if s0 != s1:
            bad[s0].add("세션 넘김 보유")
            bad[s1].add("세션 넘김 보유")
            continue
        ep["session"] = s0
        good.append(ep)
    return good, bad


def ep_state(ep, t, market, upto_all=False):
    """Process fills with ts <= t. Returns qty, avg, per-share buy cost, net realized."""
    qty, avg, bcost, realized = 0, 0.0, 0.0, 0.0
    for f in ep["fills"]:
        if not upto_all and f["ts"] > t:
            break
        if f["side"] == "BUY":
            c = side_cost(f["price"], f["qty"], market, ep["name"])
            avg = (avg * qty + f["price"] * f["qty"]) / (qty + f["qty"])
            bcost = (bcost * qty + c) / (qty + f["qty"])
            qty += f["qty"]
        else:
            q = f["qty"]
            realized += (f["price"] - avg) * q - bcost * q - side_cost(f["price"], q, market, ep["name"])
            qty -= q
    return qty, avg, bcost, realized


def liquidate(qty, avg, bcost, price, market, name):
    return (price - avg) * qty - bcost * qty - side_cost(price, qty, market, name)


# ---------------------------------------------------------------- price paths
class Path:
    def __init__(self):
        self.obs = collections.defaultdict(list)   # sym -> [(time, price)] sorted
        self.opens = collections.defaultdict(dict)  # sym -> {bar_start: open} (KS)

    def finish(self):
        for s in self.obs:
            self.obs[s].sort()
        self._times = {s: [x[0] for x in v] for s, v in self.obs.items()}

    def mark(self, sym, t):
        ts = self._times.get(sym)
        if not ts:
            return None
        i = bisect.bisect_right(ts, t) - 1
        if i < 0 or t - ts[i] > FRESH:
            return None
        return self.obs[sym][i][1]

    def exit_price(self, sym, t, market):
        if market == "KS":
            o = self.opens.get(sym, {})
            ks = sorted(k for k in o if k >= t)
            if ks and ks[0] - t <= FRESH:
                return o[ks[0]]
            return self.mark(sym, t)
        ts = self._times.get(sym) or []
        i = bisect.bisect_right(ts, t)
        if i < len(ts) and ts[i] - t <= FRESH:
            return self.obs[sym][i][1]
        return self.mark(sym, t)


def ks_path(day):
    p = Path()
    base = os.path.join(DATA, "paper", "daytrade", "ks_minute_archive")
    files = [os.path.join(base, f"{day}.json"), os.path.join(base, "universe", f"{day}.json")]
    have = set()
    for fp in files:
        if not os.path.exists(fp):
            continue
        with open(fp, encoding="utf-8") as fh:
            bars = (json.load(fh) or {}).get("bars", {}) or {}
        for sym, rows in bars.items():
            if not rows:
                continue
            have.add(sym)
            for b in rows:
                start = dt.datetime.strptime(b["timestamp"], "%Y-%m-%d %H:%M")
                p.obs[sym].append((start + MIN, float(b["close"])))
                p.opens[sym][start] = float(b["open"])
    p.finish()
    return p, have


_US_PATH = None


def us_path():
    global _US_PATH
    if _US_PATH is None:
        p = Path()
        for fp in sorted(glob.glob(os.path.join(DATA, "paper", "daytrade", "runtime_log_history", "us-*.jsonl"))):
            with open(fp, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    m = r.get("meta") or {}
                    try:
                        price = float(m.get("current_price") or 0)
                        q = int(float(m.get("position_qty") or 0))
                    except Exception:
                        continue
                    if price > 0 and q > 0 and r.get("symbol"):
                        p.obs[r["symbol"]].append((parse_ts(r["timestamp"]), price))
        p.finish()
        _US_PATH = p
    return _US_PATH


# ---------------------------------------------------------------- simulation
def grid_for(eps):
    t0 = min(e["start"] for e in eps).replace(second=0, microsecond=0) + MIN
    t1 = max(e["end"] for e in eps).replace(second=0, microsecond=0) + MIN
    g, t = [], t0
    while t <= t1:
        g.append(t)
        t += MIN
    return g


def pnl_at(eps, t, path, market, cutoff=None):
    """Intraday P&L at t over episodes that started at or before cutoff. None if a held mark is stale."""
    total = 0.0
    for ep in eps:
        if ep["start"] > t or (cutoff is not None and ep["start"] > cutoff):
            continue
        qty, avg, _bc, realized = ep_state(ep, t, market)
        total += realized
        if qty > 0:
            m = path.mark(ep["sym"], t)
            if m is None:
                return None
            total += (m - avg) * qty
    return total


def close_out(eps, t, path, market, cutoff):
    """Final P&L when everything open at t is sold at the exit price; later episodes dropped."""
    total, per = 0.0, []
    for ep in eps:
        if ep["start"] > cutoff:
            continue
        qty, avg, bc, realized = ep_state(ep, t, market)
        if qty > 0:
            px = path.exit_price(ep["sym"], t, market)
            realized += liquidate(qty, avg, bc, px, market, ep["name"])
        total += realized
        per.append(realized)
    return total, per


def full(eps, market, cutoff=None):
    per = [ep_state(ep, None, market, upto_all=True)[3] for ep in eps if cutoff is None or ep["start"] <= cutoff]
    return sum(per), per


def simulate_day(eps, path, market, budget, x):
    tgt = budget * x / 100.0
    trail = budget * (x / 2.0) / 100.0
    loss = budget * x / 100.0
    grid = grid_for(eps)
    base, base_per = full(eps, market)
    out = {"base": (base, base_per, False, False)}
    t_hit, t_c, c_kind = None, None, None
    for t in grid:
        v = pnl_at(eps, t, path, market)
        if v is None:
            continue
        if t_c is None and (v >= tgt or v <= -loss):
            t_c, c_kind = t, ("target" if v >= tgt else "loss")
        if v >= tgt:
            t_hit = t
            break
    if t_hit is None:
        out["T"] = out["A"] = out["B"] = (base, base_per, False, False)
    else:
        tv, tp = close_out(eps, t_hit, path, market, t_hit)
        out["T"] = (tv, tp, True, False)
        av, ap = full(eps, market, cutoff=t_hit)
        out["A"] = (av, ap, True, False)
        peak, t_b = None, None
        for t in grid:
            if t < t_hit:
                continue
            v = pnl_at(eps, t, path, market, cutoff=t_hit)
            if v is None:
                continue
            peak = v if peak is None else max(peak, v)
            if v <= peak - trail and t > t_hit:
                t_b = t
                break
        if t_b is None:
            out["B"] = (av, ap, True, False)
        else:
            bv, bp = close_out(eps, t_b, path, market, t_hit)
            out["B"] = (bv, bp, True, False)
    if t_c is None:
        out["C"] = (base, base_per, False, False)
    else:
        cv, cp = close_out(eps, t_c, path, market, t_c)
        out["C"] = (cv, cp, c_kind == "target", c_kind == "loss")
    return out, (t_hit, t_c, c_kind)


def coverage(eps, path, market):
    grid = grid_for(eps)
    held = fresh = 0
    for t in grid:
        for ep in eps:
            if ep["start"] > t:
                continue
            qty = ep_state(ep, t, market)[0]
            if qty > 0:
                held += 1
                if path.mark(ep["sym"], t) is not None:
                    fresh += 1
    return held, fresh


def mdd(series):
    cum = peak = 0.0
    worst = 0.0
    for v in series:
        cum += v
        peak = max(peak, cum)
        worst = min(worst, cum - peak)
    return worst


def fmt(v, unit):
    return f"{v:+,.0f}{unit}" if unit == "원" else f"{unit}{v:+,.2f}"


def main():
    with open(os.path.join(HERE, "PREREG.md"), "rb") as fh:
        print("PREREG sha256:", hashlib.sha256(fh.read()).hexdigest())
    print("data:", DATA, "| run:", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("비용: 편도 0.10% + 반 틱 | X =", XS, "| 트레일 = X/2 | 손실 한도 = X | US 환율 가정", USD_KRW)
    for lane in LANES:
        run_lane(lane, drop_carry=False)
    print("\n" + "#" * 78)
    print("[계획 밖 점검] PREREG에서는 세션을 넘긴 에피소드가 있으면 그 세션 전체를 뺐다.")
    print("아래는 세션을 넘긴 에피소드만 빼고 나머지 거래로 그 세션을 다시 본 것이다. 판정에는 쓰지 않는다.")
    print("넘긴 포지션은 실제 엔진에서는 그날 손익에 들어가므로 이 점검은 실제 경로와 다르다.")
    for lane in LANES:
        run_lane(lane, drop_carry=True)


def run_lane(lane, drop_carry=False):
    if True:
        market, unit, budget = lane["market"], lane["unit"], lane["budget"]
        fills = load_fills(lane)
        eps, bad = build_episodes(fills, market)
        sessions = sorted(set(session_of(f["ts"], market) for f in fills))
        print("\n" + "=" * 78)
        print(("[계획 밖] " if drop_carry else "") + f"{lane['name']} | 예산 {budget:,.0f}{unit if unit == '원' else ' USD'} | 체결 {len(fills)}건 | 거래 세션 {len(sessions)}일 | 정상 에피소드 {len(eps)}개")
        by_day = collections.defaultdict(list)
        for ep in eps:
            by_day[ep["session"]].append(ep)
        usable, skipped = [], collections.Counter()
        skip_detail = []
        for day in sessions:
            reasons = set(bad.get(day, set()))
            if drop_carry:
                reasons.discard("세션 넘김 보유")
            if reasons:
                bad_day = {day: reasons}
            else:
                bad_day = {}
            if day in bad_day:
                for r in sorted(bad[day]):
                    skipped[r] += 1
                skip_detail.append(f"{day}: " + ", ".join(sorted(bad_day[day])))
                continue
            deps = by_day.get(day, [])
            if not deps:
                skipped["정상 에피소드 없음"] += 1
                skip_detail.append(f"{day}: 정상 에피소드 없음")
                continue
            if market == "KS":
                path, have = ks_path(day)
                missing = sorted(set(e["sym"] for e in deps) - have)
                if missing:
                    skipped["분봉 없음"] += 1
                    skip_detail.append(f"{day}: 분봉 없음 {missing}")
                    continue
            else:
                path = us_path()
            held, fresh = coverage(deps, path, market)
            if held == 0 or fresh / held < 0.9:
                skipped["경로 관측 90% 미만"] += 1
                skip_detail.append(f"{day}: 경로 관측 {fresh}/{held}")
                continue
            usable.append((day, deps, path, fresh / held))
        print(f"판정 가능 {len(usable)}일 / 판정 불가 {len(sessions) - len(usable)}일 {dict(skipped)}")
        for s in skip_detail:
            print("  불가", s)
        if not usable:
            return
        n_eps = sum(len(d[1]) for d in usable)
        print(f"판정 가능한 날의 에피소드 {n_eps}개, 경로 관측률 최저 {min(d[3] for d in usable):.0%}")
        # sanity: gross realized vs booked
        rows = {}
        for x in XS:
            days = {}
            trig = {}
            for day, deps, path, _c in usable:
                res, tinfo = simulate_day(deps, path, market, budget, x)
                days[day] = res
                trig[day] = tinfo
            rows[x] = (days, trig)
        base_days = [rows[XS[0]][0][d]["base"][0] for d, *_ in usable]
        base_eps = [p for d, *_ in usable for p in rows[XS[0]][0][d]["base"][1]]
        print("\n일별 기준 손익:", ", ".join(f"{d} {fmt(v, unit)}({v / budget * 100:+.2f}%)" for (d, *_), v in zip(usable, base_days)))
        hdr = f"{'규칙':<10}{'총손익':>14}{'예산%':>8}{'평균':>12}{'중앙':>12}{'표준편차':>12}{'최소':>12}{'최대':>12}{'MDD':>12}{'승일':>7}{'에피승률':>9}{'도달':>5}{'피한손실':>12}{'놓친이익':>12}"
        def line(label, vals, per, hits, deltas, extra=""):
            pos = sum(d for d in deltas if d > 0)
            neg = sum(d for d in deltas if d < 0)
            winday = sum(1 for v in vals if v > 0)
            winep = sum(1 for v in per if v > 0)
            sd = statistics.pstdev(vals) if len(vals) > 1 else 0.0
            print(f"{label:<10}{fmt(sum(vals), unit):>14}{sum(vals) / budget * 100:>+7.2f}%{fmt(statistics.mean(vals), unit):>12}{fmt(statistics.median(vals), unit):>12}{fmt(sd, unit).replace('+', ''):>12}{fmt(min(vals), unit):>12}{fmt(max(vals), unit):>12}{fmt(mdd(vals), unit):>12}{winday:>4}/{len(vals):<2}{winep:>5}/{len(per):<3}{hits:>5}{fmt(pos, unit):>12}{fmt(neg, unit):>12}{extra}")
        print("\n" + hdr)
        line("기준", base_days, base_eps, 0, [])
        verdict_input = collections.defaultdict(list)
        for x in XS:
            days, trig = rows[x]
            for key, label in (("T", "T 정리"), ("A", "(a)중지"), ("B", "(b)트레일"), ("C", "(c)+손실")):
                vals = [days[d][key][0] for d, *_ in usable]
                per = [p for d, *_ in usable for p in days[d][key][1]]
                hits = sum(1 for d, *_ in usable if days[d][key][2])
                lhits = sum(1 for d, *_ in usable if days[d][key][3])
                deltas = [days[d][key][0] - days[d]["base"][0] for d, *_ in usable if days[d][key][2] or days[d][key][3]]
                extra = f"  손실한도 도달 {lhits}일" if key == "C" else ""
                line(f"{label} {x:g}%", vals, per, hits, deltas, extra)
                verdict_input[key].append((x, sum(vals), mdd(vals), hits))
            hit_days = [(d, trig[d][0]) for d, *_ in usable if trig[d][0] is not None]
            if hit_days:
                print("   ", f"X={x:g}% 목표 도달:", ", ".join(f"{d} {t.strftime('%H:%M')}" for d, t in hit_days))
            print()
        base_total, base_mdd = sum(base_days), mdd(base_days)
        print("판정 (PREREG 통과 기준):")
        for key, label in (("T", "T 정리"), ("A", "(a) 진입만 중지"), ("B", "(b) 트레일"), ("C", "(c) 목표+손실 한도")):
            res = verdict_input[key]
            better = [r for r in res if r[1] > base_total + 1e-9]
            ok_mdd = [r for r in better if r[2] >= base_mdd - 1e-9]
            sample_ok = len(usable) >= 20
            hit_ok = [r for r in res if r[3] >= 5]
            if not sample_ok:
                v = "보류(표본 부족: 판정 가능 %d일 < 20)" % len(usable)
            elif len(better) >= 4 and len(ok_mdd) >= 4 and len(hit_ok) >= 4:
                v = "PAPER/shadow 도입 검토 권장"
            elif not hit_ok:
                v = "보류(표본 부족: 목표 도달 5일 이상인 X 없음)"
            else:
                v = "비권장"
            print(f"  {label}: 기준보다 총손익 큰 X {len(better)}/5, 그중 MDD 안 나쁜 X {len(ok_mdd)}/5, 도달≥5일 X {len(hit_ok)}/5 → {v}")
        # 계획 밖 점검: 장부 실현손익(수수료 전)과 이 모델의 총실현(비용 전) 비교
        gross = 0.0
        for d, deps, *_ in usable:
            for ep in deps:
                qty, avg = 0, 0.0
                for f in ep["fills"]:
                    if f["side"] == "BUY":
                        avg = (avg * qty + f["price"] * f["qty"]) / (qty + f["qty"]); qty += f["qty"]
                    else:
                        gross += (f["price"] - avg) * f["qty"]; qty -= f["qty"]
        booked = sum(f["booked"] for d, deps, *_ in usable for ep in deps for f in ep["fills"] if f["side"] == "SELL")
        print(f"\n[계획 밖 점검] 판정 가능한 날 체결가 기준 총실현(비용 전) {fmt(gross, unit)} vs 장부 runtime.realized 합 {fmt(booked, unit)}")


if __name__ == "__main__":
    main()
