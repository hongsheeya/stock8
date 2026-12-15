"""Upbit public candles for the frequent-trading study (no keys, quotation API only).

Same paging as research/2026-10/coin/fetch_upbit_hist.py (GET /v1/candles/minutes/{unit},
`to` cursor, candle_date_time_utc = bar open), with two changes for this run:
- at most ~4 requests per second (the LIVE coin shadow worker shares this IP),
  and a long pause (60 s, growing) on HTTP 429;
- resumable: each page is appended to <market>_<unit>m.part.csv, and a rerun
  continues from the oldest bar already saved.

  python fetch.py 5 KRW-BTC,KRW-ETH,KRW-XRP,KRW-SOL 2025-10-21T00:00:00
  python fetch.py 1 KRW-BTC,KRW-ETH,KRW-XRP 2025-10-21T00:00:00 2025-04-21T00:00:00

Output: ./data/<market>_<unit>m.csv (t,o,h,l,c,v; t = UTC ISO bar open), not committed.
"""
import csv
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = {"User-Agent": "research-client/1.0", "Accept": "application/json"}
MIN_GAP = 0.26  # seconds between request starts -> <= ~3.8 req/s
_last = [0.0]


def get(url):
    pause_429 = 60.0
    for attempt in range(12):
        wait = _last[0] + MIN_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as res:
                return json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                print("429 -> sleep", pause_429, flush=True)
                time.sleep(pause_429)
                pause_429 = min(pause_429 * 2, 600)
                continue
            if exc.code == 404:
                return []
            time.sleep(3.0 + 2 * attempt)
        except Exception as exc:  # network hiccup
            print("retry", attempt, type(exc).__name__, flush=True)
            time.sleep(3.0 + 2 * attempt)
    raise RuntimeError("failed " + url)


def fetch(unit, market, end_iso, start_iso=None):
    os.makedirs(DATA, exist_ok=True)
    final = os.path.join(DATA, f"{market}_{unit}m.csv")
    if os.path.exists(final):
        print(market, unit, "exists", flush=True)
        return
    part = final.replace(".csv", ".part.csv")
    to, seen = end_iso, 0
    if os.path.exists(part):
        with open(part, newline="") as f:
            ts = [row[0] for row in csv.reader(f) if row]
        if ts:
            to, seen = min(ts), len(ts)
    stop = datetime.datetime.fromisoformat(start_iso) if start_iso else None
    calls = 0
    with open(part, "a", newline="") as f:
        w = csv.writer(f)
        while True:
            q = {"market": market, "count": 200, "to": to.replace("T", " ")}
            data = get(f"https://api.upbit.com/v1/candles/minutes/{unit}?" + urllib.parse.urlencode(q))
            calls += 1
            if not data:
                break
            for c in data:
                w.writerow([c["candle_date_time_utc"], c["opening_price"], c["high_price"], c["low_price"],
                            c["trade_price"], c["candle_acc_trade_volume"]])
            seen += len(data)
            oldest = data[-1]["candle_date_time_utc"]
            if len(data) < 200 or (stop and datetime.datetime.fromisoformat(oldest) <= stop):
                break
            to = oldest
            if calls % 200 == 0:
                f.flush()
                print(market, unit, "progress", oldest, calls, flush=True)
    rows = {}
    with open(part, newline="") as f:
        for row in csv.reader(f):
            if row and (not start_iso or row[0] >= start_iso) and row[0] < end_iso:
                rows[row[0]] = row
    out = [rows[k] for k in sorted(rows)]
    with open(final + ".tmp", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "o", "h", "l", "c", "v"])
        w.writerows(out)
    os.replace(final + ".tmp", final)
    os.remove(part)
    print(market, unit, len(out), out[0][0] if out else "-", out[-1][0] if out else "-", "calls", calls, flush=True)


if __name__ == "__main__":
    unit = int(sys.argv[1])
    end = sys.argv[3]
    start = sys.argv[4] if len(sys.argv) > 4 else None
    for m in sys.argv[2].split(","):
        fetch(unit, m, end, start)
