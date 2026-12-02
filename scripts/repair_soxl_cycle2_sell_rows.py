"""LIVE SOXL 사이클 #2 매도 행 복구 — 기본은 계획만 출력하고 DB에 쓰지 않는다.

11-28 LIVE: 사이클 #2(dvijhiqxrdslimffqukbunqzisxccpde)는 11/17 외부 매수로 자동
생성됐다. 그때 이미 134주를 들고 있었지만 그 매수 기록은 원장에 없다. 11/24, 11/28,
12/01 체결 동기화 뒤 `_recalculate_cycle_from_trades`가 원장만으로 다시 계산했고,
매도 행의 누적 칸을 원장 평단으로 덮어썼다.

- 11/23 SELL 30 @ 43.21: 평단 43.76 / -1.51%로 저장됨.
  체결 기록(IB_PARTIAL_SELL_FILLED)은 실현 -$1,251.43, 잔량 135주.
- 11/27 SELL 16 @ 36.57: 평단 33.04 / +10.41%로 저장됨.
  체결 기록은 실현 -$623.54(FireGate 평단 75.45), 잔량 149주.
- 11/30 SELL 14 @ 39.60: 평단 33.04 / +19.56%로 저장됨.
  체결 기록은 실현 -$503.29(평단 75.45), 잔량 135주.
- 12/01 SELL 14 @ 45.67은 체결 당시 값이 남아 있어 대상이 아니다(그때는 원장 합계가
  음수가 되어 기존 과매도 가드가 재계산을 막았다).

이력 화면과 대시보드는 매도 행의 avg_buy_price로 실현손익을 계산한다
(page.history/api.py, page.dashboard/api.py). 그래서 손실 매도가 이익으로 보인다.

이 스크립트는 대상 매도 행의 avg_buy_price, profit_rate, total_qty_after,
total_spent_after를 체결 당시 trade_log 기록으로 되돌린다.
- 매수 행과 사이클 값은 바꾸지 않는다(사이클은 FireGate·브로커 정렬이 맞춘다).
- 평단 = (체결금액 - 수수료 - 실현손익) / 수량. 실현손익과 잔량은 체결 이벤트에서 읽는다.

--apply는 다음이 모두 맞을 때만 쓴다.
- 확인 문구가 계획 출력과 정확히 같다(대상 행의 현재 값과 고칠 값을 담은 해시).
- 대상 행이 각각 정확히 하나이고, 이벤트도 각각 정확히 하나다.
- 사이클이 SOXL이고 진행 중(ACTIVE·HOLDING·PAUSED·PENDING_EXTENSION)이다.

쓰기 전에 대상 행을 JSON으로 백업하고, 쓴 뒤 다시 읽어 검증한다. 주문·FireGate·KIS는 부르지 않는다.
원장 재계산 가드(fix/ib-ledger-recalc-guard)가 LIVE에 반영된 뒤에 실행해야 다음 체결
동기화가 다시 덮어쓰지 않는다.
"""
import argparse
import datetime
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CYCLE_ID = "dvijhiqxrdslimffqukbunqzisxccpde"
SYMBOL = "SOXL"
TARGETS = (
    # broker order no, trade date, qty, price
    ("0030242839", "2026-11-23", 30, 43.21),
    ("0030897681", "2026-11-27", 16, 36.57),
    ("0030122961", "2026-11-30", 14, 39.60),
)
OPEN_STATUSES = ("ACTIVE", "HOLDING", "PAUSED", "PENDING_EXTENSION")
FIELDS = ("avg_buy_price", "profit_rate", "total_qty_after", "total_spent_after")
EVENT_RE = re.compile(
    r"(?P<qty>\d+)/(?P<before>\d+)주 @ \$(?P<price>[\d,]+\.?\d*), 수수료 \$(?P<fee>[\d,]+\.?\d*), "
    r"실현수익 \$(?P<realized>-?[\d,]+\.?\d*).*?잔량 (?P<remaining>\d+)주")


def _num(text):
    return float(str(text).replace(",", ""))


def _connect(path, write=False):
    if write:
        db = sqlite3.connect(str(path), timeout=30)
    else:
        db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def build_plan(db):
    refusals = []
    cycle = db.execute("select id, symbol, status, total_qty from trading_cycle where id=?", (CYCLE_ID,)).fetchone()
    if cycle is None:
        return {"rows": [], "refusals": ["사이클 #2를 찾지 못함"]}
    if str(cycle["symbol"]).upper() != SYMBOL or str(cycle["status"]).upper() not in OPEN_STATUSES:
        refusals.append(f"사이클 상태가 맞지 않음: {cycle['symbol']} {cycle['status']}")
    events = [dict(r) for r in db.execute(
        "select id, created, message from trade_log where cycle_id=? and event_type='IB_PARTIAL_SELL_FILLED' "
        "order by created", (CYCLE_ID,))]
    rows = []
    for order_no, day, qty, price in TARGETS:
        found = [dict(r) for r in db.execute(
            "select * from cycle_trade where cycle_id=? and broker_order_no=? and action='SELL'", (CYCLE_ID, order_no))]
        if len(found) != 1:
            refusals.append(f"{day} 매도 {qty}주 행이 {len(found)}개")
            continue
        row = found[0]
        if (int(float(row["filled_qty"] or 0)) != qty or abs(float(row["filled_price"] or 0) - price) > 1e-6
                or str(row["trade_date"] or "")[:10] != day):
            refusals.append(f"{day} 매도 행의 수량·가격·날짜가 예상과 다름")
            continue
        if str(row.get("status") or "FILLED").upper() != "FILLED":
            refusals.append(f"{day} 매도 행 상태가 FILLED가 아님: {row.get('status')}")
            continue
        matches = []
        for event in events:
            m = EVENT_RE.search(str(event["message"] or ""))
            if m and int(m.group("qty")) == qty and abs(_num(m.group("price")) - price) < 1e-6:
                matches.append((event, m))
        if len(matches) != 1:
            refusals.append(f"{day} 매도 {qty}주 체결 이벤트가 {len(matches)}개")
            continue
        event, m = matches[0]
        commission = _num(m.group("fee"))
        realized = _num(m.group("realized"))
        remaining = int(m.group("remaining"))
        if int(m.group("before")) - qty != remaining:
            refusals.append(f"{day} 체결 이벤트의 매도 전 수량·잔량이 맞지 않음")
            continue
        amount = float(row["filled_amount"] or 0) or qty * price
        if abs(float(row["commission"] or 0) - commission) > 0.005:
            refusals.append(f"{day} 매도 행 수수료({row['commission']})가 체결 이벤트({commission})와 다름")
            continue
        avg = (amount - commission - realized) / qty
        proposed = {
            "avg_buy_price": round(avg, 6),
            "profit_rate": round(realized / (avg * qty) * 100, 2),
            "total_qty_after": remaining,
            "total_spent_after": round(avg * remaining, 4),
        }
        current = {k: row.get(k) for k in FIELDS}
        rows.append({"id": row["id"], "trade_date": day, "qty": qty, "price": price, "realized": realized,
                     "event_created": event["created"], "current": current, "proposed": proposed})
    return {"rows": rows, "refusals": refusals}


def confirm_phrase(plan):
    payload = json.dumps([[r["id"], r["current"], r["proposed"]] for r in plan["rows"]], sort_keys=True, default=str)
    return f"SOXL cycle2 sells {hashlib.sha256(payload.encode()).hexdigest()[:8]}"


def describe(plan):
    lines = ["LIVE SOXL 사이클 #2 매도 행 복구 계획 (읽기 전용)"]
    for r in plan["rows"]:
        lines.append(f"- {r['trade_date']} SELL {r['qty']} @ {r['price']} (체결 기록 {r['event_created']}, 실현 {r['realized']:+.2f})")
        for k in FIELDS:
            lines.append(f"    {k}: {r['current'].get(k)} -> {r['proposed'][k]}")
    if plan["refusals"]:
        lines.append("적용 불가:")
        lines.extend(f"  - {x}" for x in plan["refusals"])
    elif all(all(abs(float(r['current'].get(k) or 0) - float(r['proposed'][k])) < 1e-6 for k in FIELDS) for r in plan["rows"]):
        lines.append("이미 체결 기록과 같음 — 쓸 것 없음")
    else:
        lines.append(f"확인 문구: \"{confirm_phrase(plan)}\"")
    return "\n".join(lines)


def apply(db_path, plan, confirm_text, out_dir):
    if plan["refusals"]:
        raise SystemExit("적용 불가: " + "; ".join(plan["refusals"]))
    if str(confirm_text or "").strip() != confirm_phrase(plan):
        raise SystemExit("확인 문구가 계획과 다릅니다. 계획을 다시 출력해 확인하세요.")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = out_dir / f"repair-soxl-cycle2-sells-{stamp}.json"
    db = _connect(db_path, write=True)
    try:
        db.execute("begin immediate")
        fresh = build_plan(db)
        if confirm_phrase(fresh) != confirm_phrase(plan) or fresh["refusals"]:
            raise SystemExit("계획 이후 데이터가 바뀌었습니다. 다시 계획을 출력하세요.")
        snapshot = [dict(db.execute("select * from cycle_trade where id=?", (r["id"],)).fetchone()) for r in fresh["rows"]]
        backup.write_text(json.dumps({"cycle_id": CYCLE_ID, "rows": snapshot, "plan": fresh}, ensure_ascii=False,
                                     indent=2, default=str), encoding="utf-8")
        for r in fresh["rows"]:
            sets = ", ".join(f"{k}=?" for k in FIELDS)
            db.execute(f"update cycle_trade set {sets} where id=?", [r["proposed"][k] for k in FIELDS] + [r["id"]])
        for r in fresh["rows"]:
            after = dict(db.execute("select * from cycle_trade where id=?", (r["id"],)).fetchone())
            for k in FIELDS:
                if abs(float(after[k] or 0) - float(r["proposed"][k])) > 1e-6:
                    raise SystemExit(f"검증 실패: {r['trade_date']} {k}")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return backup


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(ROOT / "data/live/trading.db"))
    parser.add_argument("--apply", action="store_true", help="계획대로 대상 행을 쓴다")
    parser.add_argument("--confirm", default="", help="계획 출력의 확인 문구를 그대로")
    parser.add_argument("--out-dir", default=str(ROOT / "data/reconciliation-audits"))
    args = parser.parse_args(argv)
    db = _connect(args.db)
    try:
        plan = build_plan(db)
    finally:
        db.close()
    print(describe(plan))
    if args.apply:
        backup = apply(args.db, plan, args.confirm, args.out_dir)
        print(f"적용 완료. 백업: {backup}")
    return 0 if not plan["refusals"] else 2


if __name__ == "__main__":
    sys.exit(main())
