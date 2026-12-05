"""국내 단타 청산 사후분석 — 읽기 전용.

읽는 것: data/<live|paper>/trading.db 의 trade_log (sqlite mode=ro), KIS 1분봉 보관본
(ks_minute_archive, universe), 추천 이력, 실행 로그 사본. 주문·스위치·잠금·설정 변경,
서버 API, KIS/Yahoo 조회는 하지 않는다. 파일 쓰기는 사용자가 준 --json-out/--csv-out
경로뿐이고 데이터 루트 안에는 쓰지 않는다. 8자리 이상 숫자(계좌·주문번호)는 가린다.

판정 기준은 research/2026-12/ks/exit_postmortem/PREREG.md 에 고정되어 있다.
"""
import argparse
import csv
import datetime as dt
import json
import re
import sqlite3
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# daytrade_engine._REGIME_TREND_ETFS: ETF -> (side, index proxy).
REGIME_ETFS = {
    "114800": ("BEAR", "069500"), "252670": ("BEAR", "069500"), "251340": ("BEAR", "229200"),
    "122630": ("BULL", "069500"), "233740": ("BULL", "229200"),
}
STRATEGY_GROUPS = {"paper_regime_trend": "REGIME_TREND", "vrev": "VREV",
                   "paper_momentum_ride": "MOMENTUM", "volume_breakout": "VOLUME_BREAKOUT"}
STRATEGY_LABELS = {"REGIME_TREND": "방향 추세", "VREV": "V-REV", "MOMENTUM": "급등주 편승",
                   "VOLUME_BREAKOUT": "거래량 돌파", "OTHER": "기타"}
# Checked in order; the first match wins.
REASON_RULES = (
    ("INDEX_VWAP", ("지수 VWAP 회복",)),
    ("INDEX_OPEN", ("지수 시가 복귀",)),
    ("STOP", ("손절",)),
    ("TRAIL_STOP", ("추적 청산",)),
    ("CLOSE_FLATTEN", ("장마감",)),
    ("TAKE_PROFIT", ("잭팟", "목표 수익", "달성 청산")),
    ("SYMBOL_VWAP", ("VWAP 이탈", "VWAP/20봉")),
)
REASON_LABELS = {"INDEX_VWAP": "지수 VWAP", "INDEX_OPEN": "지수 시가 복귀", "STOP": "손절",
                 "TRAIL_STOP": "고점 대비 추적", "CLOSE_FLATTEN": "장마감 정리",
                 "TAKE_PROFIT": "잭팟·목표가", "SYMBOL_VWAP": "종목 VWAP 이탈", "OTHER": "기타"}
TAGS = ("STRONG_WINNER", "WORKED", "FAILED_STOP", "FAILED_FADE", "CHOPPY", "UNTAGGED")
VERDICT_LABELS = {"COMPLIANT": "준수", "VIOLATION": "위반", "BORDERLINE": "경계", "UNKNOWN": "판정 불가"}
QUADRANTS = ("Q1 준수·유리", "Q2 준수·불리", "Q3 위반·유리", "Q4 위반·불리", "판정 불가")
MODES = ("live", "paper")

# PR #62: fallback-snapshot exits that read "VWAP 아래" while the index was far
# above its VWAP. A correct rule check must flag all three as violations.
KNOWN_FALLBACK_EXITS = (
    ("paper", "2026-11-09", "11:59:27", "122630"),
    ("paper", "2026-11-27", "13:05:25", "122630"),
    ("paper", "2026-12-01", "12:37:27", "122630"),
)

DEFAULT_PARAMS = {
    "r_pct": 1.5,                 # 1R = the trend rule's default stop
    "early_pct": 1.5,             # EARLY: post-exit 60 min high >= +1R ...
    "early_window_min": 60,       # ... within this window, and the day close above the exit
    "horizons": (15, 30, 60),
    "outcome_horizon_min": 30,    # favourable outcome: price 30 min later <= exit
    "borderline_pct": 0.05,
    "decision_lag_sec": 10,
    "signal_bar_min": 5,          # daytrade_regime_trend_signal_bar_min default
    "close_window_start": "15:10",
    "close_window_end": "15:20",
    "strong_r": 1.0,
    "worked_r": 0.2,
    "fade_mfe_r": 0.5,
    "merge_sec": 120,
    "known_case_tolerance_sec": 180,
}

NO_DATA = "데이터 없음"
FILL_CONFIRM = re.compile(r"접수 후 체결 확인|시장가 (매수|매도) 체결 확인")
EVENT_RE = re.compile(r"^DT_KS_(BUY|SELL)")
INDEX_REASON_RE = re.compile(r"지수 (\d{6}) ([+-]?\d+(?:\.\d+)?)% · VWAP (아래|위)")
_LONG_DIGITS = re.compile(r"\d{8,}")
_HEXISH = re.compile(r"^[0-9a-fA-F]{16,}$")


# --------------------------------------------------------------------------- utils
def mask_text(value):
    """Hide runs of 8+ digits (account and order numbers). Six-digit codes,
    prices with separators and dashed dates stay."""
    return _LONG_DIGITS.sub(lambda m: "*" * len(m.group()), str(value))


def mask_obj(obj):
    if isinstance(obj, str):
        return mask_text(obj)
    if isinstance(obj, dict):
        return {mask_text(k): mask_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask_obj(v) for v in obj]
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return round(obj, 4)
    if isinstance(obj, int) and abs(obj) >= 10 ** 7:
        return mask_text(obj)
    return obj


def display_path(path, base=None):
    """A path for output: relative to `base` when inside it, else only its last
    two parts (no home folder or user name); per-user hash folders become <user>."""
    path = Path(path)
    if base is not None:
        try:
            path = path.resolve().relative_to(Path(base).resolve())
        except ValueError:
            path = Path(*path.parts[-2:])
    else:
        path = Path(*path.parts[-2:]) if len(path.parts) > 2 else path
    parts = ["<user>" if _HEXISH.match(part) else part for part in path.parts]
    return mask_text(Path(*parts).as_posix()) if parts else ""


def find_data_root(explicit=None, start=ROOT):
    """--data-root, else the nearest data/ (this checkout or an enclosing one,
    e.g. the main checkout above a git worktree) that holds a trading.db."""
    if explicit:
        return Path(explicit).resolve()
    for base in (start, *start.parents):
        candidate = base / "data"
        if any((candidate / mode / "trading.db").exists() for mode in MODES):
            return candidate.resolve()
    return None


def open_ro(path):
    """sqlite read-only: a write raises sqlite3.OperationalError."""
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def read_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def parse_ts(value):
    text = str(value or "").strip().replace("T", " ")
    for fmt, size in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return dt.datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def combine(day, hhmmss):
    text = re.sub(r"\D", "", str(hhmmss or ""))
    if len(text) != 6:
        return None
    try:
        return dt.datetime.combine(day, dt.time(int(text[:2]), int(text[2:4]), int(text[4:])))
    except ValueError:
        return None


def minute_of(moment):
    return moment.hour * 60 + moment.minute


def hhmm(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def hhmm_to_min(text):
    text = str(text or "")
    try:
        return int(text[:2]) * 60 + int(text[3:5])
    except ValueError:
        return None


def pct(value, base):
    if value is None or base is None or base <= 0:
        return None
    return (value / base - 1) * 100


def to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


# --------------------------------------------------------------------------- bars
def normalize_bars(rows, day):
    """1-minute bars of `day`, sorted, one per minute, with 'min' = minutes from midnight."""
    by_min = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        stamp = str(row.get("timestamp") or "")
        if str(row.get("date") or stamp[:10]) != day:
            continue
        minute = hhmm_to_min(row.get("time") or stamp[11:16])
        if minute is None:
            continue
        bar = {"min": minute, "time": hhmm(minute),
               "open": to_float(row.get("open")), "high": to_float(row.get("high")),
               "low": to_float(row.get("low")), "close": to_float(row.get("close")),
               "volume": to_int(row.get("volume"))}
        if bar["close"] > 0:
            by_min[minute] = bar
    return [by_min[m] for m in sorted(by_min)]


class BarStore:
    """Archived KIS 1-minute bars by (date, symbol). ETF archive first, then
    the universe archive. partial_bars are not used."""

    def __init__(self, data_root):
        self.root = Path(data_root) if data_root else None
        self._days = {}

    def day(self, day):
        if day not in self._days:
            self._days[day] = self._load(day)
        return self._days[day]

    def _load(self, day):
        result = {"bars": {}, "sources": {}, "files": []}
        if self.root is None:
            return result
        # Only the live trees (PAPER keeps the shared archive); never backups/.
        trees = [self.root / mode / "daytrade" for mode in ("paper", "live")]
        groups = (("etf", [p for t in trees for p in sorted(t.glob(f"**/ks_minute_archive/{day}.json"))]),
                  ("universe", [p for t in trees for p in sorted(t.glob(f"**/ks_minute_archive/universe/{day}.json"))]))
        for kind, files in groups:
            for path in files:
                payload = read_json(path)
                if not isinstance(payload, dict):
                    continue
                result["files"].append((kind, path))
                for symbol, rows in (payload.get("bars") or {}).items():
                    symbol = str(symbol)
                    if symbol in result["bars"]:
                        continue
                    bars = normalize_bars(rows, day)
                    if bars:
                        result["bars"][symbol] = bars
                        result["sources"][symbol] = kind
        return result

    def get(self, day, symbol):
        return self.day(day)["bars"].get(str(symbol))


def cumulative_vwap(bars, upto):
    """daytrade._decorate_bars: sum(close * max(volume, 1)) / sum(max(volume, 1))."""
    pv = vol = 0.0
    for bar in bars[:upto + 1]:
        weight = max(int(bar.get("volume", 0) or 0), 1)
        pv += bar["close"] * weight
        vol += weight
    return pv / vol if vol > 0 else None


def closed_bucket_bar(bars, now_min, minutes):
    """daytrade_engine._regime_closed_bar on the bars visible at now_min (the
    forming minute included): the last bar of the newest complete bucket.
    Returns (index into bars, bar) or (None, None)."""
    visible = [(i, b) for i, b in enumerate(bars) if b["min"] <= now_min]
    if not visible:
        return None, None
    now_bucket = now_min // minutes
    last_of_bucket, latest_bucket = {}, -1
    for i, bar in visible:
        bucket = bar["min"] // minutes
        latest_bucket = max(latest_bucket, bucket)
        if bucket < now_bucket:
            last_of_bucket[bucket] = (i, bar)
    for bucket in sorted(last_of_bucket, reverse=True):
        i, bar = last_of_bucket[bucket]
        if bar["min"] % minutes == minutes - 1 or latest_bucket > bucket:
            return i, bar
    return None, None


def index_view(bars, now_min, minutes=5):
    """The index as the trend rule saw it at now_min: closed bucket close,
    cumulative VWAP at that bar and move from the day open."""
    if not bars:
        return None
    idx, bar = closed_bucket_bar(bars, now_min, minutes) if minutes > 0 else (None, None)
    basis = f"{minutes}분 버킷"
    if bar is None:
        # The engine then judges the latest bar; use the last closed minute.
        closed = [(i, b) for i, b in enumerate(bars) if b["min"] < now_min]
        if not closed:
            return None
        idx, bar = closed[-1]
        basis = "1분봉(버킷 미완성)"
    vwap = cumulative_vwap(bars, idx)
    day_open = bars[0]["open"] or bars[0]["close"]
    close = bar["close"]
    if not vwap or not day_open:
        return None
    return {"bar_time": bar["time"], "close": close, "vwap": vwap, "basis": basis,
            "move_pct": pct(close, day_open), "gap_pct": pct(close, vwap), "day_open": day_open}


def last_closed_bar(bars, now_min):
    """(index, bar) of the newest bar that closed before the minute now_min."""
    closed = [(i, b) for i, b in enumerate(bars or []) if b["min"] < now_min]
    return closed[-1] if closed else (None, None)


def excursions(bars, entry_time, exit_time, entry_price, exit_price):
    """MAE/MFE of a long position in % of the entry price.

    Bars strictly between the entry minute and the exit minute, plus both fill
    prices. The entry and exit minute bars are left out: they also hold prices
    from before the entry / after the exit."""
    if not bars or entry_time is None or exit_time is None or not entry_price or not exit_price:
        return None
    if entry_time.date() != exit_time.date() or exit_time < entry_time:
        return None
    entry_min, exit_min = minute_of(entry_time), minute_of(exit_time)
    window = [b for b in bars if entry_min < b["min"] < exit_min]
    highs = [entry_price, exit_price] + [b["high"] for b in window if b["high"] > 0]
    lows = [entry_price, exit_price] + [b["low"] for b in window if b["low"] > 0]
    expected = max(0, exit_min - entry_min - 1)
    return {"mfe_pct": max(0.0, pct(max(highs), entry_price)), "mae_pct": max(0.0, -pct(min(lows), entry_price)),
            "max_high": max(highs), "min_low": min(lows), "window_bars": len(window),
            "window_expected": expected}


def track_after(bars, start_time, ref_price, horizons, window_min):
    """Prices after start_time vs ref_price: close of the (start minute + N)
    bar (the last bar at or before it), the day close and the high/low from the
    next minute through `window_min` and through the close."""
    if not bars or start_time is None or not ref_price:
        return None
    start_min = minute_of(start_time)
    after = [b for b in bars if b["min"] > start_min]
    last = bars[-1]
    out = {"bars_after": len(after), "day_close": last["close"], "day_close_time": last["time"],
           "day_close_pct": pct(last["close"], ref_price) if after else None,
           "close_auction_missing": last["min"] >= 15 * 60 + 30 and last["volume"] == 0,
           "horizons": {}}
    for n in horizons:
        target = start_min + n
        point = [b for b in after if b["min"] <= target] if target <= last["min"] else []
        out["horizons"][n] = {"time": point[-1]["time"], "close": point[-1]["close"],
                              "pct": pct(point[-1]["close"], ref_price)} if point else None
    window = [b for b in after if b["min"] <= start_min + window_min]
    out["window_high_pct"] = pct(max(b["high"] for b in window), ref_price) if window else None
    out["window_low_pct"] = pct(min(b["low"] for b in window), ref_price) if window else None
    out["window_truncated"] = start_min + window_min > last["min"]
    out["high_to_close_pct"] = pct(max(b["high"] for b in after), ref_price) if after else None
    out["low_to_close_pct"] = pct(min(b["low"] for b in after), ref_price) if after else None
    return out


# --------------------------------------------------------------------------- classification
def classify_reason(reason):
    text = str(reason or "")
    for category, needles in REASON_RULES:
        if any(needle in text for needle in needles):
            return category
    return "OTHER"


def strategy_group(strategy_id, *texts):
    """By strategy id; else by the entry reason first, then the exit reason.
    The momentum rule's close flatten reuses "방향 추세 장마감 평탄화", so the
    exit text alone cannot tell the two apart."""
    group = STRATEGY_GROUPS.get(str(strategy_id or "").strip())
    if group:
        return group
    for text in texts:
        text = str(text or "")
        if "추세 진입" in text or "방향 추세" in text:
            return "REGIME_TREND"
        if "급등주" in text:
            return "MOMENTUM"
        if "거래량 돌파" in text:
            return "VOLUME_BREAKOUT"
        if "V-REV" in text.upper() or "VREV" in text.upper():
            return "VREV"
    return "OTHER"


def tag_trade(realized_r, mfe_r, reason_cat, params=DEFAULT_PARAMS):
    if realized_r is None:
        return "UNTAGGED"
    if reason_cat == "STOP" or realized_r <= -1.0:
        return "FAILED_STOP"
    if realized_r >= params["strong_r"]:
        return "STRONG_WINNER"
    if realized_r >= params["worked_r"]:
        return "WORKED"
    if mfe_r is None:
        return "UNTAGGED"
    if mfe_r >= params["fade_mfe_r"]:
        return "FAILED_FADE"
    return "CHOPPY"


def is_early(post, params=DEFAULT_PARAMS):
    if not post or post.get("window_high_pct") is None or post.get("day_close_pct") is None:
        return None
    return post["window_high_pct"] >= params["early_pct"] and post["day_close_pct"] > 0


def outcome(post, params=DEFAULT_PARAMS):
    """(favourable, reference): price `outcome_horizon_min` after the exit, or
    the day close when that is past the last bar, at or below the exit."""
    if not post or not post.get("bars_after"):
        return None, None
    point = post["horizons"].get(params["outcome_horizon_min"])
    if point is not None:
        return point["pct"] <= 0, f"+{params['outcome_horizon_min']}분"
    if post.get("day_close_pct") is None:
        return None, None
    return post["day_close_pct"] <= 0, "당일 종가"


def quadrant(verdict, favourable):
    if verdict == "COMPLIANT" and favourable is True:
        return QUADRANTS[0]
    if verdict == "COMPLIANT" and favourable is False:
        return QUADRANTS[1]
    if verdict == "VIOLATION" and favourable is True:
        return QUADRANTS[2]
    if verdict == "VIOLATION" and favourable is False:
        return QUADRANTS[3]
    return QUADRANTS[4]


# --------------------------------------------------------------------------- rule checks
def _verdict(satisfied_any, miss_pct, params):
    if satisfied_any:
        return "COMPLIANT"
    if miss_pct is not None and abs(miss_pct) <= params["borderline_pct"]:
        return "BORDERLINE"
    return "VIOLATION"


def _instants(exit_time, params):
    return [exit_time, exit_time - dt.timedelta(seconds=params["decision_lag_sec"])]


def check_index_rule(proxy_bars, side, exit_time, mode, params=DEFAULT_PARAMS):
    """Recompute the trend exit on the archived index bars (vwap or open mode)."""
    if not proxy_bars:
        return {"verdict": "UNKNOWN", "basis": f"지수 분봉 {NO_DATA}"}
    views = []
    for moment in _instants(exit_time, params):
        view = index_view(proxy_bars, minute_of(moment), params["signal_bar_min"])
        if view:
            views.append(view)
    if not views:
        return {"verdict": "UNKNOWN", "basis": "청산 시각 이전 지수 봉 없음"}

    def satisfied(view):
        if mode == "open":
            return view["move_pct"] < 0 if side == "BULL" else view["move_pct"] > 0
        return view["close"] < view["vwap"] if side == "BULL" else view["close"] >= view["vwap"]

    primary = views[0]
    hit = [v for v in views if satisfied(v)]
    miss = primary["move_pct"] if mode == "open" else primary["gap_pct"]
    verdict = _verdict(bool(hit), miss, params)
    shown = hit[0] if hit else primary
    rule = ("시가 대비 " + ("< 0" if side == "BULL" else "> 0")) if mode == "open" else \
        ("종가 < VWAP" if side == "BULL" else "종가 ≥ VWAP")
    note = "" if not hit or hit[0] is primary else f" ({params['decision_lag_sec']}초 전 기준)"
    gap = shown["move_pct"] if mode == "open" else shown["gap_pct"]
    near = verdict == "COMPLIANT" and abs(gap) <= params["borderline_pct"]
    if near:
        note += f" · 근접(±{params['borderline_pct']}% 이내)"
    return {"verdict": verdict, "side": side, "rule": rule, "near_threshold": near,
            "index_bar_time": shown["bar_time"], "index_close": shown["close"],
            "index_vwap": shown["vwap"], "index_gap_pct": shown["gap_pct"],
            "index_move_pct": shown["move_pct"], "index_basis": shown["basis"],
            "basis": (f"{shown['basis']} {shown['bar_time']} 종가 {shown['close']:,.0f} vs VWAP {shown['vwap']:,.1f} "
                      f"({shown['gap_pct']:+.2f}%), 시가 대비 {shown['move_pct']:+.2f}% → 규칙[{rule}]{note}")}


def _parse_pct(reason, sign):
    match = re.search(("-" if sign < 0 else r"\+") + r"\s*(\d+(?:\.\d+)?)\s*%", str(reason or ""))
    if match:
        return float(match.group(1))
    match = re.search(r"목표 수익 (\d+(?:\.\d+)?)%", str(reason or "")) if sign > 0 else None
    return float(match.group(1)) if match else None


def check_price_threshold(bars, entry_time, exit_time, exit_price, threshold, below, params, label):
    """Stop (below=True) or target (below=False): did the ETF reach the level
    between the entry minute and the exit minute (both included), or fill there."""
    if threshold is None:
        return {"verdict": "UNKNOWN", "basis": f"{label} 기준가를 사유에서 찾지 못함"}
    filled = exit_price <= threshold if below else exit_price >= threshold
    if not bars or entry_time is None or entry_time.date() != exit_time.date():
        if filled:
            return {"verdict": "COMPLIANT", "basis": f"체결가 {exit_price:,.2f} {'≤' if below else '≥'} {label} {threshold:,.2f} (분봉 {NO_DATA})"}
        return {"verdict": "UNKNOWN", "basis": f"분봉 {NO_DATA}, 체결가 {exit_price:,.2f} vs {label} {threshold:,.2f}"}
    window = [b for b in bars if minute_of(entry_time) <= b["min"] <= minute_of(exit_time)]
    extreme = (min(b["low"] for b in window) if below else max(b["high"] for b in window)) if window else None
    touched = extreme is not None and (extreme <= threshold if below else extreme >= threshold)
    miss = pct(extreme, threshold) if extreme is not None else None
    verdict = _verdict(touched or filled, miss, params)
    word = "최저" if below else "최고"
    shown = f"{extreme:,.2f}" if extreme is not None else "-"
    return {"verdict": verdict, "threshold": threshold, "extreme": extreme,
            "basis": f"진입~청산 분봉 {word} {shown}, 체결 {exit_price:,.2f} vs {label} {threshold:,.2f}"}


def check_symbol_rule(bars, exit_time, exit_price, reason, params):
    """Momentum trail / VWAP break and the volume-breakout failure exit, on the
    last closed 1-minute bar before the exit."""
    if not bars:
        return {"verdict": "UNKNOWN", "basis": f"종목 분봉 {NO_DATA}"}
    results = []
    for moment in _instants(exit_time, params):
        idx, bar = last_closed_bar(bars, minute_of(moment))
        if bar is None:
            continue
        vwap = cumulative_vwap(bars, idx)
        if "추적 청산" in reason:
            peak_match = re.search(r"고점 ([\d,]+(?:\.\d+)?)", reason)
            trail = _parse_pct(reason, -1)
            if not peak_match or trail is None:
                return {"verdict": "UNKNOWN", "basis": "사유에서 고점·추적 %를 찾지 못함"}
            level = float(peak_match.group(1).replace(",", "")) * (1 - trail / 100)
            results.append((bar["close"] <= level, pct(bar["close"], level),
                            f"{bar['time']} 종가 {bar['close']:,.2f} vs 추적선 {level:,.2f}"))
        elif "VWAP/20봉" in reason:
            prior = bars[max(0, idx - 20):idx]
            low_20 = min(b["low"] for b in prior) if prior else None
            ok = (vwap is not None and exit_price < vwap) or (low_20 is not None and exit_price < low_20)
            results.append((ok, pct(exit_price, vwap),
                            f"체결 {exit_price:,.2f} vs {bar['time']} VWAP {vwap:,.2f} / 20봉 저점 "
                            + (f"{low_20:,.2f}" if low_20 else "-")))
        else:
            results.append((vwap is not None and bar["close"] < vwap, pct(bar["close"], vwap),
                            f"{bar['time']} 종가 {bar['close']:,.2f} vs VWAP {vwap:,.2f}"))
    if not results:
        return {"verdict": "UNKNOWN", "basis": "청산 시각 이전 마감 봉 없음"}
    hit = [r for r in results if r[0]]
    verdict = _verdict(bool(hit), results[0][1], params)
    return {"verdict": verdict, "basis": (hit[0] if hit else results[0])[2]}


def check_compliance(ex, store, params=DEFAULT_PARAMS):
    cat, reason = ex["reason_cat"], ex["reason"]
    exit_time, exit_price = ex["exit_time"], ex["exit_price"]
    if cat in ("INDEX_VWAP", "INDEX_OPEN"):
        pair = REGIME_ETFS.get(ex["symbol"])
        if not pair:
            return {"verdict": "UNKNOWN", "basis": "방향 추세 ETF 목록 밖 종목"}
        side, proxy = pair
        result = check_index_rule(store.get(ex["date"], proxy), side, exit_time,
                                  "open" if cat == "INDEX_OPEN" else "vwap", params)
        result["proxy"] = proxy
        logged = INDEX_REASON_RE.search(reason)
        if logged:
            result["logged_move_pct"] = float(logged.group(2))
            result["logged_side"] = logged.group(3)
        return result
    bars = ex.get("_bars")
    entry = ex.get("entry_price")
    if cat == "STOP":
        stop = _parse_pct(reason, -1)
        if not entry:
            return {"verdict": "UNKNOWN", "basis": "진입 평단 미상"}
        return check_price_threshold(bars, ex.get("entry_time"), exit_time, exit_price,
                                     entry * (1 - stop / 100) if stop is not None else None, True, params, "손절가")
    if cat == "TAKE_PROFIT":
        target = _parse_pct(reason, +1)
        if not entry:
            return {"verdict": "UNKNOWN", "basis": "진입 평단 미상"}
        return check_price_threshold(bars, ex.get("entry_time"), exit_time, exit_price,
                                     entry * (1 + target / 100) if target is not None else None, False, params, "목표가")
    if cat in ("TRAIL_STOP", "SYMBOL_VWAP"):
        return check_symbol_rule(bars, exit_time, exit_price, reason, params)
    if cat == "CLOSE_FLATTEN":
        start, end = hhmm_to_min(params["close_window_start"]), hhmm_to_min(params["close_window_end"])
        inside = start <= minute_of(exit_time) < end
        return {"verdict": "COMPLIANT" if inside else "VIOLATION",
                "basis": f"청산 {exit_time:%H:%M:%S}, 창 {params['close_window_start']}~{params['close_window_end']}"}
    return {"verdict": "UNKNOWN", "basis": "판정 대상 아닌 사유"}


# --------------------------------------------------------------------------- trade_log
def load_trade_rows(db_path, mode, since=None, until=None):
    """KS day-trade rows of trade_log, read-only, normalised. User ids become
    1, 2, ... and are never printed."""
    conn = open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT user_id, symbol, event_type, action, order_no, filled_price, filled_qty, "
            "message, raw_response, created FROM trade_log "
            "WHERE event_type LIKE 'DT_KS_%' ORDER BY created, id").fetchall()
    finally:
        conn.close()
    users, out = {}, []
    for user_id, symbol, event_type, action, order_no, price, qty, message, raw_text, created_raw in rows:
        created = parse_ts(created_raw)
        match = EVENT_RE.match(str(event_type or ""))
        if created is None or not match:
            continue
        day = created.strftime("%Y-%m-%d")
        if (since and day < since) or (until and day > until):
            continue
        try:
            raw = json.loads(raw_text or "{}")
        except ValueError:
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
        order = raw.get("order") if isinstance(raw.get("order"), dict) else {}
        evidence = runtime.get("evidence") if isinstance(runtime.get("evidence"), dict) else {}
        event_type = str(event_type)
        kind = ("PENDING" if event_type.endswith("_PENDING") else "ERROR" if event_type.endswith("_ERROR")
                else "FILL" if str(action).upper() in ("BUY", "SELL") else "OTHER")
        reason = str(runtime.get("reason") or "") or str(message or "").split(" | ")[-1]
        post = runtime.get("post_position_qty")
        out.append({
            "mode": mode, "user": users.setdefault(user_id, len(users) + 1), "symbol": str(symbol or ""),
            "event_type": event_type, "side": match.group(1), "kind": kind,
            "qty": to_int(qty), "price": to_float(price), "created": created,
            "order_time": combine(created.date(), order.get("order_time")),
            "order_no": str(order_no or order.get("order_no") or ""),
            "reason": reason, "strategy_id": str(raw.get("strategy_id") or evidence.get("strategy_id") or ""),
            "runtime_avg": to_float(runtime.get("avg_price")),
            "post_qty": to_int(post) if post is not None else None, "name": str(raw.get("name") or ""),
            "evidence_vwap": to_float(evidence.get("vwap")),
        })
    return out


def vwap_crosscheck(fills, store):
    """The engine logs the symbol's own VWAP of its last closed 1-minute bar
    (runtime.evidence.vwap) on entries. Recompute it from the archive: equal
    values mean the VWAP formula and the bar alignment match the engine."""
    rows = []
    for fill in fills:
        logged = fill.get("evidence_vwap") or 0
        bars = store.get(fill["time"].strftime("%Y-%m-%d"), fill["symbol"]) if logged > 0 else None
        if not bars:
            continue
        idx, bar = last_closed_bar(bars, minute_of(fill["time"]))
        if bar is None:
            continue
        same = pct(cumulative_vwap(bars, idx), logged)
        prior = pct(cumulative_vwap(bars, idx - 1), logged) if idx > 0 else None
        rows.append({"mode": fill["mode"], "date": fill["time"].strftime("%Y-%m-%d"), "time": fill["time"],
                     "symbol": fill["symbol"], "logged": logged, "bar_time": bar["time"],
                     "diff_pct": same, "diff_prior_pct": prior})
    return rows


def resolve_fills(rows):
    """Fill rows with their decision-side time and real reason. A fill logged
    only as "체결 확인" takes the reason and order time of its _PENDING row."""
    pendings = [r for r in rows if r["kind"] == "PENDING"]
    fills = []
    for row in rows:
        if row["kind"] != "FILL" or row["qty"] <= 0 or row["price"] <= 0:
            continue
        fill = dict(row, reason_source="fill", time_source="order_time")
        confirm_only = bool(FILL_CONFIRM.search(fill["reason"]))
        if confirm_only or fill["order_time"] is None:
            same = [p for p in pendings if p["user"] == fill["user"] and p["symbol"] == fill["symbol"]
                    and p["side"] == fill["side"] and p["created"].date() == fill["created"].date()
                    and p["created"] <= fill["created"]]
            by_no = [p for p in same if p["order_no"] and p["order_no"] == fill["order_no"]]
            link = (by_no or same or [None])[-1]
            if link is not None:
                if confirm_only:
                    fill["reason"], fill["reason_source"] = link["reason"], "pending"
                if fill["order_time"] is None:
                    fill["order_time"] = link["order_time"] or link["created"]
                    fill["time_source"] = "pending"
        if fill["order_time"] is None or fill["order_time"] > fill["created"] + dt.timedelta(seconds=60):
            fill["order_time"], fill["time_source"] = fill["created"], "created"
        fill["time"] = fill["order_time"]
        fills.append(fill)
    fills.sort(key=lambda f: (f["time"], f["created"]))
    return fills, pendings


def build_exits(fills, pendings, params=DEFAULT_PARAMS):
    """Round trips per (mode, user, symbol) within one day. Returns (exits,
    data-quality issues). Every SELL fill is an exit of the open position;
    SELL fills of the same reason and order (or within merge_sec) merge."""
    exits, issues = [], []
    groups = {}
    for fill in fills:
        groups.setdefault((fill["mode"], fill["user"], fill["symbol"]), []).append(fill)

    def finish(ep):
        if not ep["exits"]:
            issues.append({"type": "NO_EXIT", "mode": ep["mode"], "date": ep["date"], "symbol": ep["symbol"],
                           "detail": f"{ep['entry_time']:%H:%M:%S} 매수 {ep['bought']}주 — 같은 날 청산 기록 없음 (보유 이월 또는 기록 누락)"})
        elif ep["pos"] > 0:
            issues.append({"type": "RESIDUAL_QTY", "mode": ep["mode"], "date": ep["date"], "symbol": ep["symbol"],
                           "detail": f"매수 {ep['bought']}주 중 {ep['sold']}주만 매도 기록 — 잔량 {ep['pos']}주 청산 기록 없음"})
            for ex in ep["exits"]:
                ex["residual_unlogged"] = ep["pos"]

    for (mode, user, symbol), items in groups.items():
        ep = None
        for fill in items:
            day = fill["time"].strftime("%Y-%m-%d")
            if ep is not None and ep["date"] != day:
                finish(ep)
                ep = None
            if fill["side"] == "BUY":
                if ep is None:
                    ep = {"mode": mode, "user": user, "symbol": symbol, "date": day, "name": fill["name"],
                          "entry_time": fill["time"], "entry_reason": fill["reason"], "entry_source": "fill",
                          "strategy_id": fill["strategy_id"], "pos": 0, "avg": 0.0, "bought": 0, "sold": 0, "exits": []}
                ep["avg"] = (ep["pos"] * ep["avg"] + fill["qty"] * fill["price"]) / (ep["pos"] + fill["qty"])
                ep["pos"] += fill["qty"]
                ep["bought"] += fill["qty"]
                continue
            if ep is None:
                # A SELL with no BUY fill that day: restore the entry from the
                # BUY order receipt and the engine's recorded average price.
                receipt = [p for p in pendings if p["user"] == user and p["symbol"] == symbol and p["side"] == "BUY"
                           and p["created"].date() == fill["time"].date() and p["created"] <= fill["created"]]
                receipt = receipt[-1] if receipt else None
                avg = fill["runtime_avg"] if fill["runtime_avg"] > 0 else None
                entry_time = (receipt["order_time"] or receipt["created"]) if receipt else None
                source = "restored" if (receipt and avg) else "unknown"
                held = (fill["post_qty"] or 0) + fill["qty"] if fill["post_qty"] is not None else fill["qty"]
                ep = {"mode": mode, "user": user, "symbol": symbol, "date": day, "name": fill["name"],
                      "entry_time": entry_time if avg else None, "entry_reason": receipt["reason"] if receipt else "",
                      "entry_source": source, "strategy_id": fill["strategy_id"] or (receipt or {}).get("strategy_id", ""),
                      "pos": held, "avg": avg or 0.0, "bought": held, "sold": 0, "exits": []}
                issues.append({"type": "ENTRY_RESTORED" if source == "restored" else "ENTRY_UNKNOWN",
                               "mode": mode, "date": day, "symbol": symbol,
                               "detail": ("매수 체결 행 없음 — 접수 " + (f"{entry_time:%H:%M:%S}" if entry_time else "-")
                                          + (f"·엔진 평단 {avg:,.2f}로 진입 복원" if source == "restored" else " · 진입가 미상"))})
            last = ep["exits"][-1] if ep["exits"] else None
            merge = (last is not None and last["reason"] == fill["reason"]
                     and ((fill["order_no"] and fill["order_no"] == last["_order_no"])
                          or (fill["time"] - last["_last_fill"]).total_seconds() <= params["merge_sec"]))
            if merge:
                total = last["qty"] + fill["qty"]
                last["exit_price"] = (last["exit_price"] * last["qty"] + fill["price"] * fill["qty"]) / total
                last["qty"], last["fills"], last["_last_fill"] = total, last["fills"] + 1, fill["time"]
            else:
                ep["exits"].append({
                    "mode": mode, "user": user, "symbol": symbol, "name": ep["name"] or fill["name"], "date": day,
                    "strategy_id": ep["strategy_id"] or fill["strategy_id"], "entry_time": ep["entry_time"],
                    "entry_price": ep["avg"] or None, "entry_reason": ep["entry_reason"], "entry_source": ep["entry_source"],
                    "exit_time": fill["time"], "exit_time_source": fill["time_source"], "exit_price": fill["price"],
                    "qty": fill["qty"], "position_before": ep["pos"], "reason": fill["reason"],
                    "reason_source": fill["reason_source"], "event_type": fill["event_type"], "fills": 1,
                    "residual_unlogged": 0, "_order_no": fill["order_no"], "_last_fill": fill["time"]})
                exits.append(ep["exits"][-1])
            ep["sold"] += fill["qty"]
            ep["pos"] = max(0, ep["pos"] - fill["qty"])
            if ep["pos"] <= 0:
                finish(ep)
                ep = None
        if ep is not None:
            finish(ep)
    exits.sort(key=lambda e: (e["exit_time"], e["mode"], e["symbol"]))
    return exits, issues


# --------------------------------------------------------------------------- runtime logs
class RuntimeLogs:
    """Dated runtime-log copies: coverage and "<code> 라이브 분봉 fallback" lines."""

    def __init__(self, data_root):
        self.root = Path(data_root) if data_root else None
        self._cache = {}

    def get(self, mode, day):
        key = (mode, day)
        if key not in self._cache:
            self._cache[key] = self._load(mode, day)
        return self._cache[key]

    def _load(self, mode, day):
        if self.root is None:
            return None
        files = sorted((self.root / mode).glob(f"daytrade/**/runtime_log_history/ks-{day}.jsonl"))
        if not files:
            return None
        stamps, fallbacks = [], []
        for path in files:
            for row in read_jsonl(path):
                moment = parse_ts(row.get("timestamp"))
                if moment is None:
                    continue
                stamps.append(moment)
                message = str(row.get("message") or "")
                if "라이브 분봉 fallback" in message:
                    code = str(row.get("symbol") or message.split(" ")[0])
                    fallbacks.append((moment, code))
        if not stamps:
            return None
        return {"start": min(stamps), "end": max(stamps), "fallbacks": fallbacks}

    def fallback_evidence(self, mode, day, symbol, moment, before_min=15):
        log = self.get(mode, day)
        if not log:
            return "로그 없음"
        if not (log["start"] <= moment <= log["end"]):
            return "로그 없음(해당 시각 미보관)"
        start = moment - dt.timedelta(minutes=before_min)
        hits = [t for t, code in log["fallbacks"] if code == symbol and start <= t <= moment + dt.timedelta(minutes=1)]
        return f"fallback 기록 {hits[-1]:%H:%M:%S}" if hits else "fallback 기록 없음"


# --------------------------------------------------------------------------- analysis
def analyze_exit(ex, store, logs, params=DEFAULT_PARAMS):
    out = {k: v for k, v in ex.items() if not k.startswith("_")}
    out["strategy_group"] = strategy_group(ex["strategy_id"], ex.get("entry_reason"), ex["reason"])
    out["reason_cat"] = classify_reason(ex["reason"])
    bars = store.get(ex["date"], ex["symbol"])
    out["symbol_bars"] = bool(bars)
    out["bar_source"] = store.day(ex["date"])["sources"].get(ex["symbol"])
    r = params["r_pct"]
    entry, exit_price = ex.get("entry_price"), ex["exit_price"]
    out["realized_pct"] = pct(exit_price, entry)
    out["realized_r"] = out["realized_pct"] / r if out["realized_pct"] is not None else None
    exc = excursions(bars, ex.get("entry_time"), ex["exit_time"], entry, exit_price)
    if exc:
        out.update(mae_pct=exc["mae_pct"], mfe_pct=exc["mfe_pct"], mae_r=exc["mae_pct"] / r,
                   mfe_r=exc["mfe_pct"] / r, window_bars=exc["window_bars"], window_expected=exc["window_expected"],
                   excursion_status="ok" if exc["window_bars"] >= exc["window_expected"] else "봉 일부 누락")
    else:
        out.update(mae_pct=None, mfe_pct=None, mae_r=None, mfe_r=None, window_bars=None, window_expected=None,
                   excursion_status=f"{NO_DATA} (분봉 보관본 없음)" if not bars else f"{NO_DATA} (진입 정보 없음)")
    post = track_after(bars, ex["exit_time"], exit_price, params["horizons"], params["early_window_min"])
    out["post"] = post
    out["post_status"] = "ok" if post and post["bars_after"] else f"{NO_DATA} (분봉 보관본 없음)" if not bars else "청산 뒤 봉 없음"
    out["early"] = is_early(post, params)
    out["tag"] = tag_trade(out["realized_r"], out["mfe_r"], out["reason_cat"], params)
    compliance = check_compliance(dict(out, _bars=bars), store, params)
    out["compliance"] = compliance
    favourable, reference = outcome(post, params)
    out["favourable"], out["outcome_ref"] = favourable, reference
    out["quadrant"] = quadrant(compliance["verdict"], favourable)
    out["fake_vwap_suspect"] = out["reason_cat"] == "INDEX_VWAP" and compliance["verdict"] == "VIOLATION"
    if out["reason_cat"] in ("INDEX_VWAP", "INDEX_OPEN") and compliance.get("proxy"):
        out["log_evidence"] = logs.fallback_evidence(ex["mode"], ex["date"], compliance["proxy"], ex["exit_time"])
    else:
        out["log_evidence"] = None
    return out


def summarize(rows, key_fn):
    groups = {}
    for row in rows:
        groups.setdefault(key_fn(row), []).append(row)
    table = []
    for key in sorted(groups):
        items = groups[key]
        early_base = [r for r in items if r["early"] is not None]
        table.append({
            "key": key, "n": len(items),
            "with_bars": sum(1 for r in items if r["mae_pct"] is not None),
            "realized_avg": mean(r["realized_pct"] for r in items),
            "realized_r_avg": mean(r["realized_r"] for r in items),
            "mae_avg": mean(r["mae_pct"] for r in items), "mfe_avg": mean(r["mfe_pct"] for r in items),
            "post_high_avg": mean((r["post"] or {}).get("window_high_pct") for r in items),
            "close_after_avg": mean((r["post"] or {}).get("day_close_pct") for r in items),
            "h30_avg": mean(((r["post"] or {}).get("horizons", {}).get(30) or {}).get("pct") for r in items),
            "early": sum(1 for r in early_base if r["early"]), "early_base": len(early_base),
            "tags": dict(Counter(r["tag"] for r in items)),
            "quadrants": dict(Counter(r["quadrant"] for r in items)),
            "verdicts": dict(Counter(r["compliance"]["verdict"] for r in items)),
        })
    return table


def match_known_cases(rows, params=DEFAULT_PARAMS):
    found = []
    for mode, day, clock, symbol in KNOWN_FALLBACK_EXITS:
        target = dt.datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S")
        near = [r for r in rows if r["mode"] == mode and r["symbol"] == symbol and r["date"] == day
                and abs((r["exit_time"] - target).total_seconds()) <= params["known_case_tolerance_sec"]]
        row = min(near, key=lambda r: abs((r["exit_time"] - target).total_seconds())) if near else None
        found.append({"mode": mode, "date": day, "time": clock, "symbol": symbol,
                      "found": row is not None,
                      "verdict": row["compliance"]["verdict"] if row else None,
                      "detected": bool(row and row["fake_vwap_suspect"]),
                      "exit_time": row["exit_time"] if row else None,
                      "basis": row["compliance"].get("basis") if row else "청산 기록 없음(필터 밖 또는 없음)"})
    return found


# --------------------------------------------------------------------------- recommendations
def load_recommendations(data_root, mode, days):
    """{date: {symbol: {first_at, name, strategy_id, selected}}} from the
    recommendation history leaderboards."""
    out = {}
    if data_root is None:
        return out
    for day in days:
        files = sorted((Path(data_root) / mode).glob(f"daytrade/**/ks/recommendation_history/{day}.jsonl"))
        items = {}
        for path in files:
            for row in read_jsonl(path):
                if row.get("kind") != "recommendation" or str(row.get("market", "KS")).upper() != "KS":
                    continue
                at = parse_ts(row.get("generated_at") or row.get("at"))
                if at is None or at.strftime("%Y-%m-%d") != day:
                    continue
                selected = str((row.get("selected") or {}).get("symbol") or "")
                for item in row.get("leaderboard") or []:
                    symbol = str((item or {}).get("symbol") or "")
                    if not symbol:
                        continue
                    entry = items.setdefault(symbol, {"symbol": symbol, "first_at": at, "name": item.get("name", ""),
                                                      "strategy_id": item.get("strategy_id", ""), "selected": False,
                                                      "trade_ready": False, "appearances": 0})
                    if at < entry["first_at"]:
                        entry.update(first_at=at, strategy_id=item.get("strategy_id", ""))
                    entry["appearances"] += 1
                    entry["selected"] = entry["selected"] or symbol == selected
                    entry["trade_ready"] = entry["trade_ready"] or bool(item.get("trade_ready"))
        if items:
            out[day] = items
    return out


def missed_opportunities(recs, entered, store, mode, params=DEFAULT_PARAMS):
    rows = []
    for day, items in sorted(recs.items()):
        for symbol, item in sorted(items.items()):
            if (mode, day, symbol) in entered:
                continue
            bars = store.get(day, symbol)
            row = {"mode": mode, "date": day, "symbol": symbol, "name": item["name"],
                   "strategy_id": item["strategy_id"], "selected": item["selected"],
                   "trade_ready": item["trade_ready"], "first_at": item["first_at"], "status": "ok"}
            ref_idx, ref_bar = last_closed_bar(bars, minute_of(item["first_at"])) if bars else (None, None)
            if not bars:
                row["status"] = f"{NO_DATA} (분봉 보관본 없음)"
            elif ref_bar is None:
                row["status"] = f"{NO_DATA} (추천 시각 이전 마감 봉 없음)"
            else:
                row["ref_time"], row["ref_price"] = ref_bar["time"], ref_bar["close"]
                row["track"] = track_after(bars, item["first_at"], ref_bar["close"], params["horizons"], params["early_window_min"])
            rows.append(row)
    return rows


# --------------------------------------------------------------------------- run
def run(data_root, modes=MODES, since=None, until=None, params=DEFAULT_PARAMS):
    data_root = Path(data_root) if data_root else None
    store, logs = BarStore(data_root), RuntimeLogs(data_root)
    report = {"generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "data_root": display_path(data_root) if data_root else None,
              "modes": list(modes), "since": since, "until": until,
              "params": {k: list(v) if isinstance(v, tuple) else v for k, v in params.items()},
              "sources": {}, "exits": [], "data_quality": [], "missed": [], "vwap_crosscheck": []}
    analysed = []
    entered = set()
    for mode in modes:
        db_path = data_root / mode / "trading.db" if data_root else None
        if not db_path or not db_path.exists():
            report["sources"][mode] = {"trade_log": "DB 없음"}
            continue
        rows = load_trade_rows(db_path, mode, since, until)
        fills, pendings = resolve_fills(rows)
        exits, issues = build_exits(fills, pendings, params)
        for fill in fills:
            if fill["side"] == "BUY":
                entered.add((mode, fill["time"].strftime("%Y-%m-%d"), fill["symbol"]))
        analysed.extend(analyze_exit(ex, store, logs, params) for ex in exits)
        report["data_quality"].extend(issues)
        report["vwap_crosscheck"].extend(vwap_crosscheck(fills, store))
        days = sorted({r["created"].strftime("%Y-%m-%d") for r in rows})
        report["sources"][mode] = {"trade_log": display_path(db_path, data_root), "rows": len(rows), "fills": len(fills),
                                   "users": len({r["user"] for r in rows}), "days": days}
    report["exits"] = analysed
    exit_days = sorted({r["date"] for r in analysed})
    rec_days = set(exit_days)
    if data_root is not None:
        for mode in modes:
            for path in (data_root / mode).glob("daytrade/**/ks/recommendation_history/*.jsonl"):
                day = path.stem
                if (not since or day >= since) and (not until or day <= until):
                    rec_days.add(day)
    for mode in modes:
        recs = load_recommendations(data_root, mode, sorted(rec_days))
        report["missed"].extend(missed_opportunities(recs, entered, store, mode, params))
    archive_days = {}
    for day in sorted(rec_days | set(exit_days)):
        info = store.day(day)
        archive_days[day] = {"etf": sorted(s for s, k in info["sources"].items() if k == "etf"),
                             "universe": sorted(s for s, k in info["sources"].items() if k == "universe")}
    report["archive_days"] = archive_days
    report["aggregates"] = {
        "by_reason": summarize(analysed, lambda r: r["reason_cat"]),
        "by_strategy": summarize(analysed, lambda r: r["strategy_group"]),
        "by_mode": summarize(analysed, lambda r: r["mode"]),
        "by_mode_strategy_reason": summarize(analysed, lambda r: (r["mode"], r["strategy_group"], r["reason_cat"])),
        "by_quadrant_reason": summarize(analysed, lambda r: (r["quadrant"], r["reason_cat"])),
    }
    report["fake_vwap_suspects"] = [r for r in analysed if r["fake_vwap_suspect"]]
    report["known_cases"] = match_known_cases(analysed, params)
    return report


# --------------------------------------------------------------------------- output
def f_pct(value, digits=2):
    return "-" if value is None else f"{value:+.{digits}f}%"


def f_r(value):
    return "-" if value is None else f"{value:+.2f}R"


def f_price(value):
    if value is None:
        return "-"
    return f"{value:,.0f}" if abs(value - round(value)) < 1e-9 else f"{value:,.2f}"


def f_time(value):
    return "-" if value is None else value.strftime("%H:%M:%S")


def _ratio(hit, base):
    return "-" if not base else f"{hit}/{base} ({hit / base * 100:.0f}%)"


def render(report, details=True, missed_limit=12):
    p = report["params"]
    lines = ["# 국내 단타 청산 사후분석 (읽기 전용 — 주문·API 호출 없음)",
             f"데이터 루트: {report['data_root']} · 모드: {', '.join(m.upper() for m in report['modes'])}"
             + (f" · 기간: {report['since'] or '처음'} ~ {report['until'] or '끝'}" if report["since"] or report["until"] else ""),
             f"기준: 1R={p['r_pct']}% · EARLY=청산 후 {p['early_window_min']}분 최고 ≥ +{p['early_pct']}% 이고 종가 > 청산가 · "
             f"결과 유리=+{p['outcome_horizon_min']}분 종가(없으면 당일 종가) ≤ 청산가 · 경계 ±{p['borderline_pct']}%",
             ""]
    rows = report["exits"]
    lines.append("## 데이터 범위")
    for mode, src in report["sources"].items():
        if "rows" in src:
            lines.append(f"- {mode.upper()}: trade_log 국내 단타 행 {src['rows']}개, 체결 {src['fills']}개, 날짜 {len(src['days'])}일"
                         + (f" ({src['days'][0]} ~ {src['days'][-1]})" if src["days"] else ""))
        else:
            lines.append(f"- {mode.upper()}: {src['trade_log']}")
    no_bar = [r for r in rows if not r["symbol_bars"]]
    no_exc = [r for r in rows if r["mae_pct"] is None]
    unknown = [r for r in rows if r["compliance"]["verdict"] == "UNKNOWN"]
    lines.append(f"- 청산 건 {len(rows)}건 · 종목 분봉 {NO_DATA} {len(no_bar)}건 · MAE/MFE {NO_DATA} {len(no_exc)}건 · 규칙 판정 불가 {len(unknown)}건")
    covered = [d for d, a in report["archive_days"].items() if a["etf"] or a["universe"]]
    missing = [d for d, a in report["archive_days"].items() if not (a["etf"] or a["universe"])]
    lines.append(f"- 분봉 보관본 있는 날(청산·추천 날짜 기준): {', '.join(covered) or '-'}")
    if missing:
        lines.append(f"- 분봉 보관본 없는 날: {', '.join(missing)} → {NO_DATA}")
    if report["data_quality"]:
        lines.append("- 데이터 품질:")
        for issue in report["data_quality"]:
            lines.append(f"  - [{issue['mode'].upper()}] {issue['date']} {issue['symbol']} {issue['type']}: {issue['detail']}")
    lines.append("")

    if details:
        lines.append("## 청산 건별")
        for r in rows:
            post = r["post"] or {}
            hz = post.get("horizons", {})
            comp = r["compliance"]
            lines.append(
                f"[{r['mode'].upper()}] {r['date']} {f_time(r['exit_time'])} {r['symbol']} {STRATEGY_LABELS[r['strategy_group']]}"
                f" · {REASON_LABELS[r['reason_cat']]} | 진입 {f_time(r['entry_time'])} {f_price(r['entry_price'])}"
                + ("(복원)" if r["entry_source"] == "restored" else "")
                + f" → 청산 {f_price(r['exit_price'])} x{r['qty']} ({f_pct(r['realized_pct'])}, {f_r(r['realized_r'])})"
                + (f" 잔량 {r['residual_unlogged']}주 기록 없음" if r.get("residual_unlogged") else ""))
            if r["mae_pct"] is not None:
                excursion = f"MAE {r['mae_pct']:.2f}% ({r['mae_r']:.2f}R) · MFE {r['mfe_pct']:.2f}% ({r['mfe_r']:.2f}R)"
            else:
                excursion = f"MAE/MFE {r['excursion_status']}"
            if post.get("bars_after"):
                tracking = (" · ".join(f"+{n}분 {f_pct((hz.get(n) or {}).get('pct'))}" for n in sorted(hz))
                            + f" · 종가 {f_pct(post['day_close_pct'])}" + ("*" if post["close_auction_missing"] else "")
                            + f" · {p['early_window_min']}분 최고 {f_pct(post['window_high_pct'])}")
            else:
                tracking = f"청산 후 {r['post_status']}"
            lines.append(f"    {excursion} | {tracking}")
            lines.append(f"    태그 {r['tag']}" + (" · EARLY" if r["early"] else "")
                         + f" | 규칙 {VERDICT_LABELS[comp['verdict']]}: {comp.get('basis', '')}"
                         + (f" | 로그: {r['log_evidence']}" if r.get("log_evidence") else "")
                         + f" | 결과 {'유리' if r['favourable'] else '불리' if r['favourable'] is False else '-'}"
                         + (f"({r['outcome_ref']})" if r["outcome_ref"] else "") + f" | {r['quadrant']}")
            lines.append(f"    사유: {r['reason']}")
        lines.append("  (* 15:30 봉 거래량 0 — 보관본에 종가 동시호가 체결이 빠졌을 수 있음)")
        lines.append("")

    def table(title, data, label):
        lines.append(f"## {title}")
        lines.append("| 구분 | 건수 | 분봉 | 평균 실현 | 실현 R | 평균 MAE | 평균 MFE | +30분 | 청산 후 60분 최고 | 청산→종가 | EARLY | 태그 |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for row in data:
            tags = ", ".join(f"{k} {v}" for k, v in sorted(row["tags"].items()))
            lines.append(f"| {label(row['key'])} | {row['n']} | {row['with_bars']} | {f_pct(row['realized_avg'])} | {f_r(row['realized_r_avg'])} "
                         f"| {f_pct(row['mae_avg'])} | {f_pct(row['mfe_avg'])} | {f_pct(row['h30_avg'])} | {f_pct(row['post_high_avg'])} "
                         f"| {f_pct(row['close_after_avg'])} | {_ratio(row['early'], row['early_base'])} | {tags} |")
        lines.append("")

    agg = report["aggregates"]
    table("청산 사유별", agg["by_reason"], lambda k: REASON_LABELS[k])
    table("전략별", agg["by_strategy"], lambda k: STRATEGY_LABELS[k])
    table("모드별", agg["by_mode"], lambda k: k.upper())
    table("모드 · 전략 · 사유", agg["by_mode_strategy_reason"],
          lambda k: f"{k[0].upper()} · {STRATEGY_LABELS[k[1]]} · {REASON_LABELS[k[2]]}")

    lines.append("## 4분면 (규칙 준수 × 결과 유리)")
    quad = Counter(r["quadrant"] for r in rows)
    lines.append("| 4분면 | 건수 | 사유 구성 |")
    lines.append("|---|---|---|")
    for name in QUADRANTS:
        reasons = Counter(REASON_LABELS[r["reason_cat"]] for r in rows if r["quadrant"] == name)
        lines.append(f"| {name} | {quad.get(name, 0)} | {', '.join(f'{k} {v}' for k, v in reasons.most_common()) or '-'} |")
    verdicts = Counter((REASON_LABELS[r["reason_cat"]], r["compliance"]["verdict"]) for r in rows)
    lines.append("")
    lines.append("규칙 판정(사유별): " + "; ".join(
        f"{reason} {VERDICT_LABELS[v]} {n}" for (reason, v), n in sorted(verdicts.items())))
    lines.append("")

    lines.append("## 지수 VWAP 청산 중 가짜 의심 (재계산하면 규칙 조건 불충족)")
    suspects = report["fake_vwap_suspects"]
    if not suspects:
        lines.append("- 없음")
    for r in suspects:
        comp = r["compliance"]
        lines.append(f"- [{r['mode'].upper()}] {r['date']} {f_time(r['exit_time'])} {r['symbol']} ({comp['side']}, 지수 {comp['proxy']}): "
                     f"{comp['index_basis']} {comp['index_bar_time']} 종가 {comp['index_close']:,.0f} vs VWAP {comp['index_vwap']:,.1f} "
                     f"({comp['index_gap_pct']:+.2f}%) · 재계산 시가 대비 {comp['index_move_pct']:+.2f}% "
                     f"/ 로그 사유 {f_pct(comp.get('logged_move_pct'))} · VWAP {comp.get('logged_side', '-')} "
                     f"· 청산 {f_pct(r['realized_pct'])} · 청산→종가 {f_pct((r['post'] or {}).get('day_close_pct'))} · 로그: {r['log_evidence']}")
    borderline = [r for r in rows if r["reason_cat"] == "INDEX_VWAP" and r["compliance"]["verdict"] == "BORDERLINE"]
    for r in borderline:
        lines.append(f"- (경계) [{r['mode'].upper()}] {r['date']} {f_time(r['exit_time'])} {r['symbol']}: {r['compliance']['basis']}")
    lines.append("")

    lines.append("## VWAP 계산 대조 (진입 행의 엔진 기록 VWAP vs 보관본 재계산)")
    checks = report.get("vwap_crosscheck") or []
    if not checks:
        lines.append(f"- 대조할 기록 없음 ({NO_DATA})")
    else:
        exact = [c for c in checks if c["diff_pct"] is not None and abs(c["diff_pct"]) < 0.005]
        either = [c for c in checks if min(abs(c["diff_pct"] or 99), abs(c["diff_prior_pct"] if c["diff_prior_pct"] is not None else 99)) < 0.005]
        worst = max(min(abs(c["diff_pct"] or 99), abs(c["diff_prior_pct"] if c["diff_prior_pct"] is not None else 99)) for c in checks)
        lines.append(f"- {len(checks)}건: 직전 마감 봉 기준 일치(±0.005%) {len(exact)}건, 그 봉 또는 한 봉 앞 기준 일치 {len(either)}건, "
                     f"남은 최대 차이 {worst:.3f}%")
        for c in checks:
            if c in either:
                continue
            lines.append(f"  - [{c['mode'].upper()}] {c['date']} {f_time(c['time'])} {c['symbol']}: 기록 {c['logged']:,.2f} · "
                         f"{c['bar_time']} 기준 {f_pct(c['diff_pct'], 3)} · 한 봉 앞 {f_pct(c['diff_prior_pct'], 3)}")
    lines.append("")

    lines.append("## 알려진 대체 스냅숏 청산 재현 (PR #62)")
    for case in report["known_cases"]:
        state = ("재현됨 (위반=가짜 의심)" if case["detected"] else
                 f"재현 안 됨 ({VERDICT_LABELS.get(case['verdict'], case['verdict'])})" if case["found"] else "청산 기록 없음")
        lines.append(f"- {case['mode'].upper()} {case['date']} {case['time']} {case['symbol']}: {state}"
                     + (f" · 기록 시각 {f_time(case['exit_time'])}" if case["exit_time"] else "") + f" · {case['basis']}")
    lines.append("")

    lines.append("## 놓친 기회 (추천 leaderboard에 올랐지만 그날 매수 체결 없음)")
    missed = report["missed"]
    for mode in report["modes"]:
        items = [m for m in missed if m["mode"] == mode]
        if not items:
            lines.append(f"- {mode.upper()}: 추천 이력 없음")
            continue
        ok = [m for m in items if m["status"] == "ok"]
        lines.append(f"- {mode.upper()}: 미진입 {len(items)}건 (분봉 있음 {len(ok)}, {NO_DATA} {len(items) - len(ok)})")
        for subset_name, subset in (("전체", ok), ("selected", [m for m in ok if m["selected"]])):
            if not subset:
                continue
            tr = [m["track"] for m in subset]
            up = sum(1 for t in tr if (t["day_close_pct"] or 0) > 0)
            lines.append(f"  - {subset_name} {len(subset)}건 평균: +15분 {f_pct(mean((t['horizons'].get(15) or {}).get('pct') for t in tr))}"
                         f" · +30분 {f_pct(mean((t['horizons'].get(30) or {}).get('pct') for t in tr))}"
                         f" · +60분 {f_pct(mean((t['horizons'].get(60) or {}).get('pct') for t in tr))}"
                         f" · 종가 {f_pct(mean(t['day_close_pct'] for t in tr))}"
                         f" · 종가까지 최고 {f_pct(mean(t['high_to_close_pct'] for t in tr))}"
                         f" · 종가까지 최저 {f_pct(mean(t['low_to_close_pct'] for t in tr))}"
                         f" · 종가 상승 {_ratio(up, len(tr))}")
        ranked = sorted(ok, key=lambda m: -(m["track"]["day_close_pct"] or 0))
        for m in ranked[:missed_limit]:
            t = m["track"]
            lines.append(f"    {m['date']} {f_time(m['first_at'])} {m['symbol']} {m['name']} ({m['strategy_id']}"
                         + (", selected" if m["selected"] else "") + f") 기준 {m['ref_time']} {f_price(m['ref_price'])}"
                         f" | +15 {f_pct((t['horizons'].get(15) or {}).get('pct'))} +30 {f_pct((t['horizons'].get(30) or {}).get('pct'))}"
                         f" +60 {f_pct((t['horizons'].get(60) or {}).get('pct'))} 종가 {f_pct(t['day_close_pct'])}"
                         f" 최고 {f_pct(t['high_to_close_pct'])} 최저 {f_pct(t['low_to_close_pct'])}")
        nodata = [m for m in items if m["status"] != "ok"]
        if nodata:
            lines.append(f"    {NO_DATA}: " + ", ".join(f"{m['date']} {m['symbol']}" for m in nodata))
    lines.append("")
    lines.append("주의: 백테스트·사후 대조 결과이며 실계좌 검증이 아니다. 표본이 작아 관찰로만 본다.")
    return "\n".join(mask_text(line) for line in lines)


def _jsonable(value):
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dict):
        return {str(k) if not isinstance(k, tuple) else " / ".join(map(str, k)): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def export_rows(report):
    rows = []
    for r in report["exits"]:
        post = r["post"] or {}
        hz = post.get("horizons", {})
        comp = r["compliance"]
        rows.append({
            "mode": r["mode"], "date": r["date"], "exit_time": f_time(r["exit_time"]), "symbol": r["symbol"],
            "name": r["name"], "strategy": r["strategy_group"], "strategy_id": r["strategy_id"],
            "reason_cat": r["reason_cat"], "reason": r["reason"], "entry_time": f_time(r["entry_time"]),
            "entry_source": r["entry_source"], "entry_price": r["entry_price"], "exit_price": r["exit_price"],
            "qty": r["qty"], "position_before": r["position_before"], "residual_unlogged": r.get("residual_unlogged", 0),
            "realized_pct": r["realized_pct"], "realized_r": r["realized_r"],
            "mae_pct": r["mae_pct"], "mfe_pct": r["mfe_pct"], "mae_r": r["mae_r"], "mfe_r": r["mfe_r"],
            "excursion_status": r["excursion_status"],
            "post_15_pct": (hz.get(15) or {}).get("pct"), "post_30_pct": (hz.get(30) or {}).get("pct"),
            "post_60_pct": (hz.get(60) or {}).get("pct"), "day_close_pct": post.get("day_close_pct"),
            "post60_high_pct": post.get("window_high_pct"), "post60_low_pct": post.get("window_low_pct"),
            "post_status": r["post_status"], "early": r["early"], "tag": r["tag"],
            "verdict": comp["verdict"], "verdict_basis": comp.get("basis", ""),
            "index_bar_time": comp.get("index_bar_time"), "index_close": comp.get("index_close"),
            "index_vwap": comp.get("index_vwap"), "index_gap_pct": comp.get("index_gap_pct"),
            "logged_move_pct": comp.get("logged_move_pct"), "favourable": r["favourable"],
            "outcome_ref": r["outcome_ref"], "quadrant": r["quadrant"],
            "fake_vwap_suspect": r["fake_vwap_suspect"], "log_evidence": r["log_evidence"],
        })
    return rows


def assert_outside_data(path, data_root):
    target = Path(path).resolve()
    if data_root is not None:
        root = Path(data_root).resolve()
        if target == root or root in target.parents:
            raise SystemExit(f"데이터 루트 안에는 쓰지 않습니다: {display_path(target)}")
    return target


def write_json(path, report, data_root):
    target = assert_outside_data(path, data_root)
    payload = mask_obj(_jsonable({k: v for k, v in report.items()}))
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path, report, data_root):
    target = assert_outside_data(path, data_root)
    rows = mask_obj(export_rows(report))
    with open(target, "w", encoding="utf-8-sig", newline="") as handle:
        if not rows:
            handle.write("")
            return
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="국내 단타 청산 사후분석 (읽기 전용)")
    parser.add_argument("--data-root", help="data 폴더 (기본: 이 저장소 또는 상위 체크아웃의 data/)")
    parser.add_argument("--mode", choices=("live", "paper", "both"), default="both")
    parser.add_argument("--date", help="하루만 (YYYY-MM-DD)")
    parser.add_argument("--since", help="이 날짜부터 (YYYY-MM-DD)")
    parser.add_argument("--until", help="이 날짜까지 (YYYY-MM-DD)")
    parser.add_argument("--json-out", help="JSON 결과 경로 (데이터 루트 밖)")
    parser.add_argument("--csv-out", help="청산 건별 CSV 경로 (데이터 루트 밖)")
    parser.add_argument("--no-details", action="store_true", help="청산 건별 목록 생략")
    parser.add_argument("--missed-limit", type=int, default=12, help="놓친 기회 상위 표시 개수")
    args = parser.parse_args(argv)
    for name in ("date", "since", "until"):
        value = getattr(args, name)
        if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            parser.error(f"--{name}는 YYYY-MM-DD 형식이어야 합니다")
    if args.date:
        args.since = args.until = args.date
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    data_root = find_data_root(args.data_root)
    if data_root is None or not data_root.exists():
        raise SystemExit("data 폴더를 찾지 못했습니다. --data-root 로 지정하세요.")
    modes = MODES if args.mode == "both" else (args.mode,)
    report = run(data_root, modes, args.since, args.until)
    print(render(report, details=not args.no_details, missed_limit=args.missed_limit))
    if args.json_out:
        write_json(args.json_out, report, data_root)
    if args.csv_out:
        write_csv(args.csv_out, report, data_root)
    return report


if __name__ == "__main__":
    main()
