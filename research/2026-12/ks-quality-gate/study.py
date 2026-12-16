"""국장 단타 일반 추천(vrev·volume_breakout) 품질 게이트 점검 (PREREG.md 참고). 읽기 전용.
C:\\Users\\giguk\\stock8\\.venv\\Scripts\\python.exe -X utf8 research/2026-12/ks-quality-gate/study.py > research/2026-12/ks-quality-gate/results.txt

주문·서버·KIS 호출 없음. DB는 sqlite mode=ro, data/는 읽기만 한다. 엔진 코드(daytrade.py)는 불러 쓰되
데이터 함수는 보관 분봉으로 바꾸고 파일 쓰기 함수는 모두 막는다.
"""
import builtins
import collections
import datetime as dt
import glob
import gzip
import hashlib
import importlib.util
import json
import os
import random
import re
import sqlite3
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DATA = os.environ.get("STOCK8_DATA", r"C:\Users\giguk\stock8\data")
ARCH = os.path.join(DATA, "paper", "daytrade", "ks_minute_archive")
UARCH = os.path.join(ARCH, "universe")
LANES = {"LIVE": os.path.join(DATA, "live", "daytrade", "f20da15217e609e9eebc99f3"),
         "PAPER": os.path.join(DATA, "paper", "daytrade")}
DB = {"LIVE": "live", "PAPER": "paper"}
GENERAL = {"vrev", "volume_breakout"}
ETFS = ["069500", "229200", "122630", "233740", "252670", "114800", "251340"]
RT = 0.10            # % round-trip cost per round trip, on the buy notional
PRIOR = 9            # training sessions before the replay day (snapshot day_count 9)
MIN_SESS = 6         # engine min_sessions
SEEDS = {"LIVE": 3_000_000.0, "PAPER": 50_000_000.0}
RNG_SEED = 20261216
TODAY = "2026-12-16"


# ------------------------------------------------------------------ engine (offline)
class _Clock:
    @staticmethod
    def now():
        return dt.datetime(2026, 12, 16, 9, 0, 0)


class _Wiz:
    @staticmethod
    def model(name):
        if name == "portal/trading/kst":
            return _Clock
        raise RuntimeError(f"offline study: wiz.model({name}) not available")


builtins.wiz = _Wiz()
_spec = importlib.util.spec_from_file_location(
    "daytrade_offline", os.path.join(ROOT, "src", "portal", "trading", "model", "struct", "daytrade.py"))
daytrade = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(daytrade)


class _Struct:
    def get_config(self, _key, default=None):
        return default   # LIVE·PAPER DB에 게이트 키 재정의 없음 (PREREG 사실 1)


def _blocked_write(*_a, **_k):
    raise RuntimeError("offline study must not write")


def service():
    svc = daytrade.Daytrade(_Struct())
    svc._fs = _blocked_write
    svc._save_recommendation = lambda *a, **k: None
    svc._write_training_artifacts = lambda *a, **k: None
    svc.refresh_dynamic_candidate_universe = lambda *a, **k: None
    svc.append_recommendation_history = lambda *a, **k: False
    return svc


ZERO_COST = {"commission_bps": 0.0, "slippage_bps": 0.0, "sell_tax_bps": 0.0}


# ------------------------------------------------------------------ stats
def boot_ci(vals, rng, reps=10000):
    if len(vals) < 2:
        return (float("nan"), float("nan"))
    ms = sorted(statistics.mean(rng.choice(vals) for _ in vals) for _ in range(reps))
    return ms[int(reps * 0.025)], ms[int(reps * 0.975)]


def boot_diff_ci(a, b, rng, reps=10000):
    """CI of mean(a) - mean(b)."""
    if len(a) < 2 or len(b) < 2:
        return (float("nan"), float("nan"))
    ds = sorted(statistics.mean(rng.choice(a) for _ in a) - statistics.mean(rng.choice(b) for _ in b) for _ in range(reps))
    return ds[int(reps * 0.025)], ds[int(reps * 0.975)]


def fmt_trips(label, nets, rng):
    if not nets:
        return f"{label}: 왕복 0건"
    lo, hi = boot_ci(nets, rng)
    w = sum(1 for x in nets if x > 0)
    return (f"{label}: 왕복 {len(nets)}건 · 승 {w} ({w / len(nets):.0%}) · 거래당 평균 {statistics.mean(nets):+.3f}% "
            f"[95% {lo:+.3f}, {hi:+.3f}] · 중앙 {statistics.median(nets):+.3f}% · 최소 {min(nets):+.2f}% 최대 {max(nets):+.2f}%")


# ------------------------------------------------------------------ Q1 data
GATE_PREFIX = "단타 신규 진입 차단 (KS"
TOP_RE = re.compile(r"1순위 (.+?) (vrev|volume_breakout|[a-z_]+): (.*?) · 후보 (\d+)개 중 통과 0")


def read_jsonl(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def gate_logs(lane):
    rows = []
    for path in sorted(glob.glob(os.path.join(LANES[lane], "runtime_log_history", "ks-*.jsonl"))):
        for r in read_jsonl(path):
            msg = str(r.get("message", ""))
            if not msg.startswith(GATE_PREFIX):
                continue
            meta = r.get("meta") if isinstance(r.get("meta"), dict) else {}
            cat = str(meta.get("block_category", "") or "")
            if "잔고 조회 실패" in msg:
                cat = "cash_read"
            m = TOP_RE.search(msg)
            rows.append({"ts": r.get("timestamp", ""), "day": str(r.get("timestamp", ""))[:10], "cat": cat or "(분류 없음)",
                         "msg": msg, "top_name": m.group(1) if m else "", "top_sid": m.group(2) if m else "",
                         "top_issues": m.group(3) if m else "", "eligible": int(m.group(4)) if m else None,
                         "counts": meta.get("filtered_counts") if isinstance(meta.get("filtered_counts"), dict) else {}})
    return rows


def reco_history(lane):
    snaps, gates = [], []
    for path in sorted(glob.glob(os.path.join(LANES[lane], "ks", "recommendation_history", "*.jsonl"))):
        for r in read_jsonl(path):
            r["day"] = str(r.get("at", ""))[:10]
            (snaps if r.get("kind") == "recommendation" else gates).append(r)
    return snaps, gates


def name_map(snaps_all):
    m = {}
    for s in snaps_all:
        for row in s.get("leaderboard") or []:
            if row.get("name"):
                m.setdefault(row["name"], row.get("symbol"))
            m.setdefault(row.get("symbol"), row.get("symbol"))
    return m


def last_general_buys(lane):
    """Last BUY of vrev/volume_breakout in trade_log (+ LIVE gz archive)."""
    found = []
    path = os.path.join(DATA, DB[lane], "trading.db").replace("\\", "/")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    for created, sym, ev, raw in con.execute(
            "select created, symbol, event_type, raw_response from trade_log where event_type like 'DT_KS%' "
            "and action='BUY' and filled_qty > 0 order by created"):
        try:
            j = json.loads(raw or "{}")
        except ValueError:
            j = {}
        found.append((created[:19], sym, str(j.get("strategy_id") or "?"), "db"))
    con.close()
    for gz in sorted(glob.glob(os.path.join(DATA, DB[lane], "log-archive", "trade_log-*.jsonl.gz"))):
        with gzip.open(gz, "rt", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not str(r.get("event_type", "")).startswith("DT_KS") or r.get("action") != "BUY":
                    continue
                if float(r.get("filled_qty") or 0) <= 0:
                    continue
                try:
                    j = json.loads(r.get("raw_response") or "{}")
                except (ValueError, TypeError):
                    j = {}
                found.append((str(r.get("created", ""))[:19], r.get("symbol"), str(j.get("strategy_id") or "?"), "archive"))
    return found


# ------------------------------------------------------------------ bars
_DAY_CACHE = {}


def archive_days():
    return sorted(f[:10] for f in os.listdir(ARCH) if f.endswith(".json"))


def _load(path):
    if path not in _DAY_CACHE:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                _DAY_CACHE[path] = json.load(fh).get("bars", {}) or {}
        else:
            _DAY_CACHE[path] = {}
    return _DAY_CACHE[path]


def minute_rows(symbol, day):
    rows = _load(os.path.join(ARCH, f"{day}.json")).get(symbol)
    if not rows:
        rows = _load(os.path.join(UARCH, f"{day}.json")).get(symbol)
    return rows or None


def five_minute(rows):
    agg = collections.OrderedDict()
    for b in rows:
        m = int(b["time"][:2]) * 60 + int(b["time"][3:5])
        k = m // 5 * 5
        a = agg.get(k)
        if a is None:
            t = f"{k // 60:02d}:{k % 60:02d}"
            agg[k] = {"date": b["date"], "time": t, "timestamp": f"{b['date']} {t}", "open": float(b["open"]),
                      "high": float(b["high"]), "low": float(b["low"]), "close": float(b["close"]),
                      "volume": int(b.get("volume") or 0)}
        else:
            a["high"] = max(a["high"], float(b["high"]))
            a["low"] = min(a["low"], float(b["low"]))
            a["close"] = float(b["close"])
            a["volume"] += int(b.get("volume") or 0)
    return list(agg.values())


def sessions_for(svc, symbol, day, prior=PRIOR):
    """(train_sessions, replay_session) from archived bars, or (None, reason)."""
    days = [d for d in archive_days() if d < day]
    have = [d for d in days if minute_rows(symbol, d)]
    train_days = have[-prior:]
    today_rows = minute_rows(symbol, day)
    if not today_rows:
        return None, "당일 분봉 없음"
    if len(train_days) < MIN_SESS:
        return None, f"학습 세션 부족 ({len(train_days)} < {MIN_SESS})"
    rows = []
    for d in train_days + [day]:
        rows.extend(five_minute(minute_rows(symbol, d)))
    sess = svc._rows_to_sessions(rows, market="KS")
    return (sess[:-1], sess[-1]), None


# ------------------------------------------------------------------ train + replay
def train(svc, symbol, name, sid, train_sessions, seed):
    svc._prepare_dataset = lambda *a, **k: train_sessions
    svc.candidate_universe = lambda *a, **k: [{"symbol": symbol, "name": name or symbol, "source": "archive"}]
    captured = {}
    svc._save_profile_book_entries = lambda entries, market="KS": captured.update(entries or {})
    res = svc.auto_train(seed=seed, requested_seed=seed, strategy_id=sid, price_cap=1e15, market="KS")
    rows = [r for r in (res.get("leaderboard") or []) if r.get("strategy_id") == sid]
    if not rows:
        return None, None
    entry = captured.get(f"{symbol}:{sid}") or {}
    return rows[0], dict(entry.get("profile") or {})


def replay(svc, sid, profile, session, seed, t0="09:00"):
    """Round trips on the replay day from t0 (5-minute bucket), zero engine cost, then RT% each."""
    hh, mm = int(t0[:2]), int(t0[3:5])
    k = (hh * 60 + mm) // 5 * 5
    start = f"{k // 60:02d}:{k % 60:02d}"
    bars = [b for b in session["bars"] if b["time"] >= start]
    if len(bars) < 2:
        return []
    s = dict(session)
    s["bars"] = bars
    prof = {**(profile or {}), **ZERO_COST}
    res = svc.simulate_session(s, seed, profile=prof, strategy_id=sid)
    trips, qty, cost, proceeds, entry_ts = [], 0, 0.0, 0.0, ""
    for t in res.get("trades", []):
        q = int(t.get("qty", 0))
        px = float(t.get("price", 0))
        if t.get("side") == "BUY":
            if qty == 0:
                entry_ts, cost, proceeds = t.get("timestamp", ""), 0.0, 0.0
            qty += q
            cost += q * px
        else:
            qty -= q
            proceeds += q * px
            if qty <= 0 and cost > 0:
                gross = (proceeds - cost) / cost * 100
                net = gross - RT
                trips.append({"entry": entry_ts, "exit": t.get("timestamp", ""), "gross": gross, "net": net,
                              "krw": net / 100 * cost, "cost": cost, "reason": t.get("reason", "")})
                qty = 0
    return trips


# ------------------------------------------------------------------ issue classes
ISSUE_CLASSES = [
    ("검증 수익률", "검증수익률>0"), ("검증 손익비", "검증손익비≥1.25"), ("검증 거래 없음", "검증손익비≥1.25"),
    ("검증 승률", "검증승률≥50"), ("검증 거래빈도", "검증거래빈도≥2"), ("검증 일평균 수익", "검증일평균≥2만"),
    ("견고성", "견고성>0"), ("과최적화", "과최적화≤15"), ("MDD", "MDD≤18"),
    ("손익비", "손익비≥1.25"), ("학습 거래 없음", "손익비≥1.25"), ("승률", "승률≥40"), ("거래빈도", "거래빈도≥3"),
    ("일평균 수익", "일평균≥2.5만"), ("현재 추세정합", "추세정합"), ("그래프 검증 수익률", "그래프수익≥0.5"),
    ("그래프 음수", "그래프음수≤34%"), ("그래프 변동폭", "그래프변동≤8"),
]
ALL_CLASSES = list(dict.fromkeys(c for _, c in ISSUE_CLASSES))


def classify(issue):
    for prefix, cls in ISSUE_CLASSES:
        if str(issue).startswith(prefix):
            return cls
    return "기타:" + str(issue)[:12]


def criterion_table(rows, title):
    out = [f"  {title}: 행 {len(rows)}개, 16개 동시 통과(trade_ready) {sum(1 for r in rows if r.get('trade_ready'))}개"]
    if not rows:
        return out
    fail = collections.Counter()
    only = collections.Counter()
    nfail = collections.Counter()
    for r in rows:
        cls = set(classify(i) for i in (r.get("quality_issues") or []))
        nfail[len(cls)] += 1
        for c in cls:
            fail[c] += 1
        if len(cls) == 1:
            only[next(iter(cls))] += 1
    out.append("    기준별 미달 비율: " + ", ".join(f"{c} {fail[c] / len(rows):.0%}" for c in ALL_CLASSES if fail[c])
               + "".join(f", {c} {fail[c] / len(rows):.0%}" for c in fail if c not in ALL_CLASSES))
    out.append("    미달 기준 개수 분포: " + ", ".join(f"{k}개 {nfail[k]}" for k in sorted(nfail)))
    out.append("    1개만 미달한 행의 그 기준: " + (", ".join(f"{c} {n}" for c, n in only.most_common()) or "없음"))
    return out


# ------------------------------------------------------------------ main
def main():
    rng = random.Random(RNG_SEED)
    with open(os.path.join(HERE, "PREREG.md"), "rb") as fh:
        print(f"PREREG.md sha256 {hashlib.sha256(fh.read()).hexdigest()}")
    print(f"생성 {dt.datetime.now():%Y-%m-%d %H:%M} · 왕복 비용 {RT}% · 학습 세션 {PRIOR}(최소 {MIN_SESS}) · 부트스트랩 시드 {RNG_SEED}")
    print(f"보관 분봉 날짜 {len(archive_days())}개: {archive_days()[0]} ~ {archive_days()[-1]}")
    svc = service()

    logs = {lane: gate_logs(lane) for lane in LANES}
    hist = {lane: reco_history(lane) for lane in LANES}
    names = name_map(hist["LIVE"][0] + hist["PAPER"][0])

    # ================================================================ Q1
    print("\n" + "=" * 100 + "\nQ1. 날짜·레인별 게이트 결과\n" + "=" * 100)
    for lane in LANES:
        snaps, gates = hist[lane]
        by_day_logs = collections.defaultdict(list)
        for r in logs[lane]:
            by_day_logs[r["day"]].append(r)
        by_day_snaps = collections.defaultdict(list)
        for s in snaps:
            by_day_snaps[s["day"]].append(s)
        by_day_gates = collections.defaultdict(list)
        for g in gates:
            by_day_gates[g["day"]].append(g)
        days = sorted(set(by_day_logs) | set(by_day_snaps) | set(by_day_gates))
        print(f"\n[{lane}] 날짜 | 차단 로그 건수(사유별) | 학습 스냅숏 n · trade_ready>0 스냅숏 | entry_gate 열림(탐색) / 닫힘 | 시드 | 첫 품질 차단 1순위")
        tot_cat = collections.Counter()
        open_days = 0
        for d in days:
            cats = collections.Counter(r["cat"] for r in by_day_logs[d])
            tot_cat.update(cats)
            sn = by_day_snaps[d]
            ready = sum(1 for s in sn if (s.get("quality_guard") or {}).get("trade_ready_count") or 0)
            if ready:
                open_days += 1
            g_open = sum(1 for g in by_day_gates[d] if not g.get("block_new_entries"))
            g_expl = sum(1 for g in by_day_gates[d] if not g.get("block_new_entries") and g.get("paper_exploration"))
            g_shut = sum(1 for g in by_day_gates[d] if g.get("block_new_entries"))
            seed = sn[0].get("requested_seed") if sn else None
            first_q = next((r for r in by_day_logs[d] if r["cat"] == "quality"), None)
            top = (f"{first_q['ts'][11:16]} {first_q['top_name']} {first_q['top_sid']} ({first_q['top_issues'][:60]})"
                   if first_q else "-")
            print(f"  {d} | {sum(cats.values()):>3} ({', '.join(f'{k} {v}' for k, v in cats.most_common()) or '-'}) "
                  f"| {len(sn):>3} · {ready:>3} | {g_open}({g_expl}) / {g_shut} | {seed} | {top}")
        print(f"  합계 차단 로그 {sum(tot_cat.values())}건: {dict(tot_cat)} · 학습 통과(trade_ready>0) 스냅숏이 있던 날 {open_days}/{len(days)}")
        n_snap = len(snaps)
        n_ready = sum(1 for s in snaps if (s.get("quality_guard") or {}).get("trade_ready_count") or 0)
        print(f"  학습 스냅숏 {n_snap}개 중 trade_ready_count > 0: {n_ready}개 ({(n_ready / n_snap if n_snap else 0):.2%})")
        # lock note from counts
        locked = [r["counts"].get("locked") for r in logs[lane] if r["counts"]]
        if locked:
            print(f"  차단 로그의 잠김 제외 개수 분포: {dict(collections.Counter(locked))}")
        # top distribution of quality blocks
        tops = collections.Counter((r["top_name"], r["top_sid"]) for r in logs[lane] if r["cat"] == "quality")
        print("  품질 차단 1순위 분포: " + ", ".join(f"{n} {s} {c}" for (n, s), c in tops.most_common(10)))

    print("\n[마지막 일반 추천(vrev·volume_breakout) 실제 진입]")
    for lane in LANES:
        buys = last_general_buys(lane)
        gen = [b for b in buys if b[2] in GENERAL]
        strat = collections.Counter(b[2] for b in buys)
        print(f"  {lane}: DT_KS 매수 체결 {len(buys)}건 (전략별 {dict(strat)}), 기간 "
              f"{(min(b[0] for b in buys) if buys else '-')} ~ {(max(b[0] for b in buys) if buys else '-')}")
        if gen:
            last = max(gen)
            days_g = sorted(set(b[0][:10] for b in gen))
            print(f"    일반 추천 매수 {len(gen)}건, {len(days_g)}일. 마지막 {last[0]} {last[1]} {last[2]} ({last[3]}). 날짜: {', '.join(days_g)}")
        else:
            print("    일반 추천 매수 없음 (이 PC 기록 범위 안)")

    # ================================================================ Q2
    print("\n" + "=" * 100 + "\nQ2. 막힌 1순위 후보 재생 (보관 5분봉, 엔진 auto_train → simulate_session, 왕복 0.10%)\n" + "=" * 100)
    q2 = {}
    for lane in LANES:
        by_day = collections.defaultdict(list)
        for r in logs[lane]:
            if r["cat"] == "quality" and r["top_name"]:
                by_day[r["day"]].append(r)
        snaps = hist[lane][0]
        seed_by_day = {}
        for s in snaps:
            seed_by_day.setdefault(s["day"], float(s.get("requested_seed") or SEEDS[lane]))
        primary, sens, skipped, agree = [], [], collections.Counter(), collections.Counter()
        print(f"\n[{lane}] 날짜 | 1순위(첫 차단 시각) | 재계산 판정 | 재생 왕복")
        for d in sorted(by_day):
            seen = []
            for r in by_day[d]:
                key = (r["top_name"], r["top_sid"])
                if key not in [k for k, _ in seen]:
                    seen.append((key, r["ts"][11:16]))
            for idx, ((name, sid), t0) in enumerate(seen):
                sym = names.get(name)
                tag = "주" if idx == 0 else "민감도"
                if not sym:
                    skipped[f"{tag}: 종목코드 모름"] += 1
                    print(f"  {d} [{tag}] {name} {sid} {t0} | 종목코드 모름")
                    continue
                pack, why = sessions_for(svc, sym, d)
                if pack is None:
                    skipped[f"{tag}: {why}"] += 1
                    print(f"  {d} [{tag}] {name}({sym}) {sid} {t0} | 재생 불가: {why}")
                    continue
                tr, rep = pack
                seed = seed_by_day.get(d, SEEDS[lane])
                row, prof = train(svc, sym, name, sid, tr, seed)
                if row is None:
                    skipped[f"{tag}: 재학습 실패"] += 1
                    continue
                agree["차단 일치" if not row.get("trade_ready") else "재계산은 통과"] += 1 if tag == "주" else 0
                trips = replay(svc, sid, prof, rep, seed, t0=t0)
                for t in trips:
                    t.update({"day": d, "sym": sym, "sid": sid, "lane": lane, "seed": seed})
                (primary if tag == "주" else sens).extend(trips)
                if tag == "주":
                    q2.setdefault(lane, {}).setdefault("days", []).append((d, sum(t["krw"] for t in trips), len(trips)))
                iss = ", ".join((row.get("quality_issues") or [])[:3])
                print(f"  {d} [{tag}] {name}({sym}) {sid} {t0} | {'통과' if row.get('trade_ready') else '차단'} ({iss[:70]}) "
                      f"| {len(trips)}건 " + " ".join(f"{t['entry'][11:16]}→{t['exit'][11:16]} {t['net']:+.2f}%" for t in trips))
        nets = [t["net"] for t in primary]
        q2.setdefault(lane, {})["nets"] = nets
        print(f"  {fmt_trips(lane + ' 주(그날 첫 1순위)', nets, rng)}")
        allnets = nets + [t["net"] for t in sens]
        print(f"  {fmt_trips(lane + ' 민감도(그날 1순위 전부)', allnets, rng)}")
        by_sid = collections.defaultdict(list)
        for t in primary:
            by_sid[t["sid"]].append(t["net"])
        for sid, v in sorted(by_sid.items()):
            print(f"    {fmt_trips('  주 · ' + sid, v, rng)}")
        days = q2[lane].get("days", [])
        if days:
            dv = [x[1] for x in days]
            print(f"  주 재생 {len(days)}일, 진입 없는 날 {sum(1 for x in days if x[2] == 0)}일, 일별 손익(레인 시드 기준) 합 {sum(dv):+,.0f}원 "
                  f"평균 {statistics.mean(dv):+,.0f}원 최소 {min(dv):+,.0f} 최대 {max(dv):+,.0f}")
        print(f"  재계산 판정(주): {dict(agree)} · 건너뜀: {dict(skipped)}")

    print("\n[보조: PAPER 실측 일반 추천 왕복 (전진검증 탐색 진입 포함), 왕복 0.10% 차감]")
    rspec = importlib.util.spec_from_file_location("rrc", os.path.join(HERE, "..", "ks-regime-rule-check", "study.py"))
    rrc = importlib.util.module_from_spec(rspec)
    rspec.loader.exec_module(rrc)
    rrc.TODAY = TODAY
    paper_actual = {}
    for lane in ("paper", "live"):
        trips, anomalies = rrc.load_round_trips(lane)
        gen = [t for t in trips if t["strategy"] in GENERAL]
        paper_actual[lane] = gen
        print(f"  {lane.upper()} 전 기간: {fmt_trips('일반 추천 실측', [t['net'] for t in gen], rng)}")
        dec = [t for t in gen if t["day"] >= "2026-12-01"]
        print(f"  {lane.upper()} 12-01 ~: {fmt_trips('일반 추천 실측', [t['net'] for t in dec], rng)}")
        for sid in sorted(GENERAL):
            v = [t["net"] for t in gen if t["strategy"] == sid]
            print(f"    {fmt_trips('    ' + sid, v, rng)}")
        if gen:
            print(f"    날짜 범위 {min(t['day'] for t in gen)} ~ {max(t['day'] for t in gen)}, 원화 순손익 합 {sum(t['krw'] for t in gen):+,.0f}원, 제외 {dict(anomalies)}")

    # ================================================================ Q3
    print("\n" + "=" * 100 + "\nQ3. 기준 통과 가능성\n" + "=" * 100)
    for lane in LANES:
        snaps = hist[lane][0]
        rows = [row for s in snaps for row in (s.get("leaderboard") or [])]
        print(f"\n[{lane}] 추천 이력 리더보드 (시드 {sorted(set(s.get('requested_seed') for s in snaps))})")
        for line in criterion_table(rows, "스냅숏 행 전체"):
            print(line)
        uniq = {}
        for s in snaps:
            for row in s.get("leaderboard") or []:
                uniq.setdefault((s["day"], row.get("symbol"), row.get("strategy_id")), row)
        for line in criterion_table(list(uniq.values()), "날짜·종목·전략별 첫 행"):
            print(line)
        for sid in sorted(GENERAL):
            for line in criterion_table([r for r in uniq.values() if r.get("strategy_id") == sid], f"  {sid}"):
                print(line)

    print("\n[G. 게이트 판별력 — ETF 7종목, 직전 9세션 학습 → 다음 날 재생 (09:00부터)]")
    days = archive_days()
    grid = []
    for i, d in enumerate(days):
        if i < PRIOR:
            continue
        for sym in ETFS:
            pack, why = sessions_for(svc, sym, d)
            if pack is None:
                continue
            tr, rep = pack
            if len(tr) < PRIOR:
                continue
            for sid in ("vrev", "volume_breakout"):
                for lane, seed in SEEDS.items():
                    row, prof = train(svc, sym, sym, sid, tr, seed)
                    if row is None:
                        continue
                    trips = replay(svc, sid, prof, rep, seed)
                    grid.append({"day": d, "sym": sym, "sid": sid, "lane": lane, "ready": bool(row.get("trade_ready")),
                                 "issues": row.get("quality_issues") or [], "ret": sum(t["krw"] for t in trips) / seed * 100,
                                 "trips": trips, "row": row})
        sys.stderr.write(f"G {d} done ({len(grid)})\n")
    print(f"  후보-일 {len(grid) // 2}개 × 시드 2 ({days[PRIOR]} ~ {days[-1]}, {len(days) - PRIOR}일)")
    for lane in SEEDS:
        g = [x for x in grid if x["lane"] == lane]
        p = [x["ret"] for x in g if x["ready"]]
        f = [x["ret"] for x in g if not x["ready"]]
        print(f"\n  [{lane} 시드 {SEEDS[lane]:,.0f}] 통과 {len(p)}/{len(g)} ({(len(p) / len(g) if g else 0):.1%})")
        for sid in ("vrev", "volume_breakout"):
            gs = [x for x in g if x["sid"] == sid]
            print(f"    {sid}: 통과 {sum(1 for x in gs if x['ready'])}/{len(gs)}")
        if p:
            print(f"    통과 후보-일 다음 날 손익(시드 대비): 평균 {statistics.mean(p):+.3f}% (n={len(p)})")
        if f:
            print(f"    미달 후보-일 다음 날 손익(시드 대비): 평균 {statistics.mean(f):+.3f}% (n={len(f)}) "
                  f"[95% {boot_ci(f, rng)[0]:+.3f}, {boot_ci(f, rng)[1]:+.3f}]")
        if len(p) >= 10 and len(f) >= 10:
            lo, hi = boot_diff_ci(p, f, rng)
            print(f"    (통과 − 미달) 평균 차이 {statistics.mean(p) - statistics.mean(f):+.3f}%p [95% {lo:+.3f}, {hi:+.3f}]")
        else:
            print(f"    판별력 검정 불가: 통과 {len(p)}개 / 미달 {len(f)}개 (각 10개 이상 필요)")
        tnets = [t["net"] for x in g for t in x["trips"]]
        print(f"    {fmt_trips('전체 후보-일 재생 왕복', tnets, rng)}")
        for sid in ("vrev", "volume_breakout"):
            print(f"      {fmt_trips(sid, [t['net'] for x in g if x['sid'] == sid for t in x['trips']], rng)}")
        for line in criterion_table([x["row"] for x in g], "G 행 기준별"):
            print("  " + line)
    # H1: seed effect
    pair = collections.defaultdict(dict)
    for x in grid:
        pair[(x["day"], x["sym"], x["sid"])][x["lane"]] = x
    diff = collections.Counter()
    why = collections.Counter()
    for k, v in pair.items():
        if "LIVE" in v and "PAPER" in v:
            a, b = v["LIVE"]["ready"], v["PAPER"]["ready"]
            diff[(a, b)] += 1
            only_live = set(classify(i) for i in v["LIVE"]["issues"]) - set(classify(i) for i in v["PAPER"]["issues"])
            for c in only_live:
                why[c] += 1
    print(f"\n  H1 시드 효과 (LIVE 통과, PAPER 통과) 조합: {dict(diff)}")
    print(f"  LIVE 시드에서만 걸리는 기준(후보-일 수): {dict(why.most_common())}")

    # ================================================================ verdict
    print("\n" + "=" * 100 + "\n판정 (PREREG 규칙)\n" + "=" * 100)
    for lane in LANES:
        nets = q2.get(lane, {}).get("nets", [])
        snaps = hist[lane][0]
        ready_ratio = (sum(1 for s in snaps if (s.get("quality_guard") or {}).get("trade_ready_count") or 0) / len(snaps)) if snaps else 0
        pa = [t["net"] for t in paper_actual["paper"]]
        g = [x for x in grid if x["lane"] == lane]
        p = [x["ret"] for x in g if x["ready"]]
        f = [x["ret"] for x in g if not x["ready"]]
        if len(nets) < 20:
            verdict = f"표본 부족, 판정 보류 (왕복 {len(nets)}건 < 20) → 제안 기본값 '유지'"
        else:
            lo, hi = boot_ci(nets, rng)
            if lo > 0:
                if len(pa) >= 20 and boot_ci(pa, rng)[1] < 0:
                    verdict = "기회를 놓침이나 PAPER 실측과 상충 → '유지'"
                else:
                    verdict = "기회를 놓침 → '기준 조정(PAPER 먼저)'"
            elif hi < 0:
                verdict = ("게이트가 손실을 막음 · 학습 통과 스냅숏 비율 "
                           f"{ready_ratio:.2%} → " + ("'일반 추천 접기'" if ready_ratio < 0.01 else "'유지'"))
            else:
                if len(p) >= 10 and len(f) >= 10 and boot_diff_ci(p, f, rng)[1] < 0:
                    verdict = "구분 안 됨 · 게이트가 거꾸로 고름 → '재학습 방식 변경'"
                else:
                    verdict = "구분 안 됨 → '유지'"
        print(f"  {lane}: {verdict}" + ("  ← 제안 기준" if lane == "LIVE" else "  (참고)"))


if __name__ == "__main__":
    main()
