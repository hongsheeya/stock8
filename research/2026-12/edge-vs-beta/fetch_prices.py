"""Research only: public Yahoo daily bars for the edge-vs-beta study.

No broker imports, credentials, KIS / FireGate / app-server calls. Writes one CSV
to the path given by --out (keep it outside the repository; raw quotes are not
committed). See PREREG.md "가격 데이터".

Usage:
  .venv/Scripts/python -X utf8 research/2026-12/edge-vs-beta/fetch_prices.py --out <csv>
"""
import argparse
import csv
import time
from pathlib import Path

import yfinance as yf

SYMBOLS = {
    "069500": "069500.KS", "229200": "229200.KS", "122630": "122630.KS", "233740": "233740.KS",
    "252670": "252670.KS", "114800": "114800.KS", "251340": "251340.KS", "SOXL": "SOXL",
}
FIELDS = ["date", "symbol", "open", "high", "low", "close", "adj_close", "volume", "dividends", "splits", "source"]


def _frame(ticker, start, end):
    for attempt in range(3):
        try:
            df = yf.Ticker(ticker).history(start=start, end=end, interval="1d", auto_adjust=False,
                                           actions=True, timeout=20)
            if not df.empty:
                return df
        except Exception as exc:  # network hiccups / throttling
            print("  retry", ticker, type(exc).__name__, str(exc)[:80], flush=True)
        time.sleep(2 + 3 * attempt)
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--start", default="2026-06-01")
    parser.add_argument("--end", default="2026-12-03")  # exclusive
    args = parser.parse_args()
    rows = []
    for code, ticker in SYMBOLS.items():
        df = _frame(ticker, args.start, args.end)
        if df is None:
            print("no data", ticker, flush=True)
            continue
        for idx, bar in df.iterrows():
            rows.append({
                "date": idx.strftime("%Y-%m-%d"), "symbol": code,
                "open": float(bar.get("Open", 0) or 0), "high": float(bar.get("High", 0) or 0),
                "low": float(bar.get("Low", 0) or 0), "close": float(bar.get("Close", 0) or 0),
                "adj_close": float(bar.get("Adj Close", 0) or 0), "volume": int(bar.get("Volume", 0) or 0),
                "dividends": float(bar.get("Dividends", 0) or 0), "splits": float(bar.get("Stock Splits", 0) or 0),
                "source": "yahoo:" + ticker,
            })
        print(code, len(df), df.index[0].strftime("%Y-%m-%d"), df.index[-1].strftime("%Y-%m-%d"), flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print("wrote", len(rows), "rows")


if __name__ == "__main__":
    main()
