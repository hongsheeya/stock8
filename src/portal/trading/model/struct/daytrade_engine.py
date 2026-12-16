# =============================================================================
# Domestic Daytrade Live Engine Blueprint
# =============================================================================
import copy
import datetime
import json
import math
import os
import re
import shutil
import sys
import threading
import time as _clock

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

_TIME = wiz.model("portal/trading/kst")
_TRADING_MODE = str(os.environ.get("TRADING_MODE", "PAPER") or "PAPER").strip().upper()
_DATA_ROOT = "data/paper/daytrade" if _TRADING_MODE == "PAPER" else "data/live/daytrade"
_PAPER_MODE = _TRADING_MODE == "PAPER"
# Longer than the 120 s balance cache plus the broker's holding-update lag.
_READOPT_GRACE_SEC = 180.0
# Successful balance reads must leave a symbol out this long in a row before
# its order history is closed; one read that misses a holding closes nothing.
_FLAT_HISTORY_LAG_SEC = 1800.0
# Process-wide USD/KRW so the yfinance fallback is not hit on every signal tick.
_USD_KRW_CACHE = sys.__dict__.setdefault("_stock8_daytrade_usd_krw", {})
# Ledger paths the balance sync found unreadable and alerted the owner about;
# cleared by the next sync that reads the ledger (one alert per spell).
_UNREAD_LEDGER_ALERTS = sys.__dict__.setdefault("_stock8_daytrade_unread_ledger_alerts", {})
_PAPER_CONTINUOUS = _PAPER_MODE and str(os.environ.get("STOCK8_PAPER_CONTINUOUS", "true") or "true").lower() in ("1", "true", "yes", "on")


class _UnreadState(dict):
    """The empty map _load_state_map returns when the ledger file exists but
    could not be read or is malformed. Callers that act on what the ledger
    lacks (the balance sync and its save, the unlock notice) check `unread`
    instead of taking it for an empty ledger. A missing file is a plain
    empty dict (nothing recorded yet), as is a PAPER non-admin request.
    The mark travels with the map into _save_state_map, which keeps a copy
    of the unreadable file and alerts before saving over it. Read-modify-save
    callers take the map from _state_map_for_update (never `or {}`, which
    would drop the mark)."""
    unread = True


def _state_unread(state_map):
    return bool(getattr(state_map, "unread", False))


def _state_json_default(value):
    # season's fs.write.json default: dates as text. Anything else is not
    # JSON and fails before the ledger file is touched.
    if isinstance(value, datetime.date):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class DomesticDaytradeEngine:
    # KIS API 잔고 조회 결과 TTL 캐시 — Struct 싱글톤 cfg에 저장하나, 폴백용으로 유지
    _KIS_BALANCE_CACHE: dict = {}
    _KIS_BALANCE_CACHE_TS: float = 0.0
    _KIS_BALANCE_CACHE_TTL: float = 120.0  # 2분 캐시 (exec() 재실행 간격보다 길게)

    # 분봉 스냅샷 TTL 캐시 (12초) — 분봉 데이터+현재가 API 중복 호출 방지 (live_status 속도 개선)
    _SNAPSHOT_CACHE: dict = {}   # {"symbol.market": {"session": ..., "bar": ..., "ts": datetime}}
    _SNAPSHOT_CACHE_TTL: float = 12.0

    # 실시간 체결 데이터 기반 1분봉 조립기 (Candle Aggregator)
    _AGGREGATED_CANDLES: dict = {}  # {"symbol.market": {"ticks": [], "last_ts": datetime}}
    _AGGREGATED_CANDLES_TTL: float = 300.0  # 5분 캐시
    _KIS_PERIOD_PROFIT_UNSUPPORTED: bool = False

    def __init__(self, struct):
        self.struct = struct
        self._Daytrade = wiz.model("portal/trading/struct/daytrade")
        self._backfill_state_history_once()

    @property
    def strategy(self):
        return self._Daytrade(self.struct)

    def _fs(self):
        return wiz.project.fs()

    def _data_root(self):
        if _PAPER_MODE:
            return _DATA_ROOT
        return _DATA_ROOT + '/' + self.struct.live_data_scope

    def _state_path(self):
        return f"{self._data_root()}/live_state.json"

    def _market_key(self, market="", symbol=""):
        hint = str(market or "").upper().strip()
        if self._is_us_market(hint):
            return "US"
        if hint in ("KS", "KQ", "KR"):
            return "KS"
        sym = str(symbol or "").strip().upper()
        if sym.isdigit() and len(sym) == 6:
            return "KS"
        if sym and sym.replace(".", "").isalpha() and len(sym) <= 8:
            return "US"
        return "KS"

    def _runtime_log_path(self, market=""):
        key = self._market_key(market)
        if key == "US":
            return f"{self._data_root()}/runtime_logs_us.json"
        return f"{self._data_root()}/runtime_logs_ks.json"

    def _market_from_event_type(self, event_type="", symbol=""):
        event = str(event_type or "").upper()
        if event.startswith("DT_US_"):
            return "US"
        if event.startswith("DT_KS_"):
            return "KS"
        return self._market_key(symbol=symbol)

    def _dt_event_type(self, action="", market="", symbol=""):
        prefix = "DT_US" if self._market_key(market, symbol) == "US" else "DT_KS"
        return f"{prefix}_{str(action or '').upper()}"

    _EXPLICIT_FILL_STATUSES = ("FILLED", "EXECUTED", "DONE", "COMPLETE", "COMPLETED")

    def _explicit_state_fill(self, order):
        """(qty, price) when a saved state order carries fill evidence, else None."""
        if not isinstance(order, dict):
            return None
        status = str(order.get("status", order.get("execution_status", "")) or "").upper()
        qty = max(0, self._safe_int(order.get("filled_qty", 0), 0))
        price = max(0.0, self._safe_float(order.get("filled_price", 0), 0))
        if status in self._EXPLICIT_FILL_STATUSES and qty > 0 and price > 0:
            return qty, price
        return None

    def _backfill_state_history_once(self):
        """Copy legacy state-file fills into trade_log once per server process."""
        marker = f"_stock8_daytrade_history_backfilled_{os.getpid()}_{_TRADING_MODE.lower()}"
        if getattr(sys, marker, False):
            return
        try:
            db = self.struct.db("trade_log")
            query = dict(event_type__startswith="DT_", orderby="created", order="DESC", dump=5000)

            def load_rows():
                scoped = db.rows(**query) or []
                # rows() sees only the current user's rows. Duplicates are
                # judged across every user: the scoped view let the backfill
                # insert orders the engine had already logged under ''.
                raw_rows = getattr(db, "_raw_rows", None)
                return scoped, ((raw_rows(**query) if callable(raw_rows) else None) or scoped)

            existing_rows, all_rows = load_rows()
            corrected = 0
            restored = 0
            deduped = 0

            def backfill_payload(row):
                try:
                    raw = json.loads(row.get("raw_response", "") or "{}")
                except Exception:
                    raw = {}
                runtime = raw.get("runtime", {}) if isinstance(raw, dict) else {}
                if not isinstance(runtime, dict) or runtime.get("history_backfill") is not True:
                    return None, None
                return raw, runtime

            # One fill per order number: the engine's own log first, else the
            # earliest backfill row whose saved order carries fill evidence.
            ranked = []
            for row in all_rows:
                order_no = str(row.get("order_no", "") or "").strip()
                if not order_no:
                    continue
                raw, _runtime = backfill_payload(row)
                if raw is None:
                    if self._safe_int(row.get("filled_qty", 0), 0) <= 0:
                        continue
                    rank = 0
                elif self._explicit_state_fill(raw.get("order")) is not None:
                    rank = 1
                else:
                    continue
                ranked.append((rank, str(row.get("created", "") or ""), str(row.get("id", "") or ""), order_no))
            fill_holder = {}
            for _rank, _created, row_id, order_no in sorted(ranked):
                fill_holder.setdefault(order_no, row_id)

            # A previous compatibility backfill treated every legacy order
            # number as a fill. Those rows are only broker acceptances unless
            # the saved state contains explicit fill evidence.
            for row in existing_rows:
                raw, runtime = backfill_payload(row)
                if raw is None:
                    continue
                row_id = str(row.get("id", "") or "")
                order = raw.get("order") if isinstance(raw.get("order"), dict) else {}
                fill = self._explicit_state_fill(order)
                pending = str(row.get("action", "") or "").upper() == "PENDING"
                holder = fill_holder.get(str(row.get("order_no", "") or "").strip(), row_id)
                try:
                    if fill is not None and holder == row_id:
                        # The evidence check was missing, so every restart
                        # turned the backfill's own verified fills into
                        # PENDING with qty 0. Restore the one holding the fill.
                        if pending:
                            qty, price = fill
                            action_detail = str(order.get("action", "") or raw.get("action", "") or "").upper().replace("_PENDING", "")
                            reason = str(runtime.get("reason", "") or order.get("reason", "") or "상태 파일에서 복구한 PAPER 체결")
                            raw["execution_status"] = "FILLED"
                            raw["action"] = action_detail
                            raw["message"] = reason
                            db.update({
                                "action": self._normalize_trade_action(action_detail),
                                "filled_price": price,
                                "filled_qty": qty,
                                "message": reason,
                                "raw_response": self._safe_json_dumps(raw),
                            }, id=row.get("id"))
                            restored += 1
                        continue
                    if pending and raw.get("execution_status") == "ACCEPTED_UNVERIFIED":
                        continue
                    raw["execution_status"] = "ACCEPTED_UNVERIFIED"
                    raw["action"] = f"{str(raw.get('action', row.get('action', 'ORDER')) or 'ORDER').replace('_PENDING', '')}_PENDING"
                    raw["message"] = "기존 주문 접수 기록 · KIS 체결 미확인" if fill is None else "같은 주문의 체결은 다른 기록에 반영됨"
                    db.update({
                        "action": "PENDING",
                        "filled_price": 0,
                        "filled_qty": 0,
                        "message": raw["message"],
                        "raw_response": self._safe_json_dumps(raw),
                    }, id=row.get("id"))
                    if fill is None:
                        corrected += 1
                    else:
                        deduped += 1
                except Exception:
                    continue
            if corrected or restored or deduped:
                existing_rows, all_rows = load_rows()
            existing_order_nos = {
                str(row.get("order_no", "") or "").strip()
                for row in all_rows
                if str(row.get("order_no", "") or "").strip()
            }
            inserted = 0
            for state_key, state in (self._load_state_map() or {}).items():
                if not isinstance(state, dict):
                    continue
                symbol = str(state.get("symbol", "") or str(state_key).split(".")[0]).upper()
                market = self._market_key(state.get("market", "") or (str(state_key).split(".")[1] if "." in str(state_key) else "KS"), symbol)
                for order in list(state.get("orders", []) or []):
                    if not isinstance(order, dict):
                        continue
                    action_detail = str(order.get("action", "") or "").upper()
                    action = self._normalize_trade_action(action_detail)
                    order_no = str(order.get("order_no", "") or order.get("reserve_order_no", "") or "").strip()
                    fill = self._explicit_state_fill(order)
                    if action not in ("BUY", "SELL") or not order_no or order_no in existing_order_nos or fill is None:
                        continue
                    qty, price = fill
                    created_kst = str(order.get("timestamp", "") or state.get("updated_at", "") or self._timestamp())
                    reason = str(order.get("reason", "") or "상태 파일에서 복구한 PAPER 체결")
                    payload = {
                        "symbol": symbol,
                        "market": market,
                        "name": state.get("name", "") or symbol,
                        "action": action_detail,
                        "qty": qty,
                        "price": round(price, 4),
                        "order": order,
                        "runtime": {"created_kst": created_kst, "reason": reason, "history_backfill": True},
                        "message": reason,
                        "execution_status": "FILLED",
                        "created_kst": created_kst,
                    }
                    db.insert({
                        "cycle_id": f"daytrade:{market.lower()}:{symbol}",
                        "symbol": symbol,
                        "event_type": self._dt_event_type(action=action_detail, market=market, symbol=symbol),
                        "action": action,
                        "order_no": order_no,
                        "order_price": price,
                        "order_qty": qty,
                        "filled_price": price,
                        "filled_qty": qty,
                        "message": reason,
                        "raw_response": self._safe_json_dumps(payload),
                    })
                    existing_order_nos.add(order_no)
                    inserted += 1
            setattr(sys, marker, True)
            if inserted:
                self._append_runtime_log("info", f"기존 PAPER 단타 체결 {inserted}건을 거래 DB에 복구했습니다.", market="KS")
            if corrected:
                self._append_runtime_log("warning", f"체결 근거가 없던 과거 주문 {corrected}건을 접수·확인대기로 정정했습니다.", market="KS")
            if restored:
                self._append_runtime_log("info", f"체결 근거가 있는 과거 주문 {restored}건의 체결 기록을 복원했습니다.", market="KS")
            if deduped:
                self._append_runtime_log("warning", f"같은 주문의 중복 체결 기록 {deduped}건을 접수 기록으로 정정했습니다.", market="KS")
        except Exception:
            # Startup must remain available even if a legacy state file is malformed.
            return

    def _global_lock(self, name):
        if not _PAPER_MODE:
            name = self.struct.live_data_scope + ':' + name
        key = "_trading_daytrade_engine_locks"
        locks = getattr(sys, key, None)
        if isinstance(locks, dict) is False:
            locks = {}
            setattr(sys, key, locks)
        lock = locks.get(name)
        if lock is None:
            lock = threading.RLock()
            locks[name] = lock
        return lock

    def _safe_float(self, value, default=0.0):
        try:
            value = float(value)
            return value
        except Exception:
            return default

    def _safe_int(self, value, default=0):
        try:
            return int(value)
        except Exception:
            return default

    def _config(self, key, default=""):
        """매 요청 DB 쿼리 대신 Struct 싱글톤 캐시에서 읽음 — 연결 고갈 방지"""
        return self.struct.get_config(key, default)

    def _hard_locked(self):
        return bool(getattr(self.struct, "daytrade_hard_locked", False))

    def _broker(self):
        return getattr(self.struct, 'daytrade_broker', None) or self.struct.kis_api

    def _infinite_buy_symbols(self):
        """US symbols owned by infinite buy: SOXL plus any symbol with an open cycle.

        The broker fill sync books every fill of these symbols into the cycle,
        so a day-trade order on them would corrupt the infinite-buy ledger.
        """
        cached = getattr(self, '_infinite_buy_symbols_cache', None)
        if cached and _clock.time() - cached[0] < 30:
            return set(cached[1])
        reserved = {'SOXL'}
        try:
            cycles = self.struct.db('trading_cycle')
            for status in ('ACTIVE', 'HOLDING', 'PAUSED', 'PENDING_EXTENSION'):
                for row in cycles.rows(status=status, dump=200) or []:
                    symbol = str((row or {}).get('symbol', '') or '').strip().upper()
                    if symbol:
                        reserved.add(symbol)
        except Exception:
            # Keep the last known set rather than releasing reserved symbols.
            return reserved | set((cached or (0, set()))[1])
        try:
            # 10-23 PAPER US trend hold owns QLD/SSO while it runs or holds them.
            reserved |= set(self.struct.us_trend_hold_reserved_symbols() or ())
        except AttributeError:
            pass
        except Exception:
            return reserved | set((cached or (0, set()))[1])
        self._infinite_buy_symbols_cache = (_clock.time(), frozenset(reserved))
        return reserved

    def _is_infinite_buy_symbol(self, symbol, market='US'):
        symbol = str(symbol or '').strip().upper()
        if symbol == 'SOXL':
            return True
        return str(market or '').upper() == 'US' and symbol in self._infinite_buy_symbols()

    def _hard_lock_message(self):
        return str(getattr(self.struct, "daytrade_lock_message", "단타 기능은 현재 운영 안정화를 위해 완전히 봉인되어 있습니다."))

    def _hard_locked_result(self):
        return {
            "executed": False,
            "message": self._hard_lock_message(),
            "hard_locked": True,
            "results": [],
            "candidates": [],
        }

    def _feature_enabled(self):
        if self._hard_locked():
            return False
        if _PAPER_MODE:
            return True
        return str(self._config("daytrade_feature_enabled", "false") or "false").lower() in ("1", "true", "yes", "y", "on")

    def _state_key(self, symbol, market="KS"):
        return f"{symbol}.{market}"

    _STATE_VISIBILITY_CACHE = {}

    def _daytrade_state_visible(self):
        """PAPER keeps one day-trade state file for the whole server.

        10-20 isolation test: a freshly registered PAPER user saw the admin's
        32 PAPER day trades in 거래이력, read from that shared file. Day trading
        is admin-only, so on PAPER only admins (and session-less workers) may
        read or write it. LIVE files are per broker account already."""
        if not _PAPER_MODE:
            return True
        try:
            uid = str(self.struct._current_user_id() or "").strip()
        except Exception:
            uid = ""
        if not uid:
            return True
        cached = type(self)._STATE_VISIBILITY_CACHE.get(uid)
        if cached and _clock.time() - cached[1] < 60:
            return cached[0]
        try:
            visible = bool(self.struct._current_user_is_admin(uid))
        except Exception:
            visible = False
        type(self)._STATE_VISIBILITY_CACHE[uid] = (visible, _clock.time())
        return visible

    def _load_state_map(self):
        if not self._daytrade_state_visible():
            # PAPER non-admin: no day-trade ledger of theirs (day trading is
            # admin-only); writes are refused by _save_state_map as before.
            return {}
        with self._global_lock("state_io"):
            fs = self._fs()
            if fs.exists(self._state_path()) == False:
                return {}
            # 12-05 review R3: a failed read used to return {} like an empty
            # ledger; the balance sync would then show every LIVE holding as
            # the user's own. Callers still get an empty dict, marked unread.
            try:
                payload = fs.read.json(self._state_path())
            except Exception:
                return _UnreadState()  # the file could not be opened or read
            # season's fs.read.json returns None, without raising, when the
            # text is not JSON (a file cut mid-write, an empty file); a file
            # holding `null` is no ledger either. The file exists (above),
            # so None is never "nothing recorded yet" (12-06 re-review).
            if not isinstance(payload, dict):
                return _UnreadState()
            return payload

    def _state_map_for_update(self):
        """_load_state_map() for a read-modify-save. Never `or {}`: an empty
        unread map is falsy, and swapping it for a plain dict would drop the
        mark _save_state_map keeps the unreadable file by."""
        state_map = self._load_state_map()
        return state_map if isinstance(state_map, dict) else {}

    # Atomic ledger save: os.replace attempts, and the pause before attempt n+1.
    _STATE_REPLACE_ATTEMPTS = 5
    _STATE_REPLACE_DELAY_SEC = 0.02

    def _save_state_map(self, payload):
        """Store the ledger: atomically (_write_state_file), and never over an
        unreadable file without a copy of it (12-06 order-safety re-review).

        A map read from an unreadable file (_UnreadState) holds only what its
        caller added; saving it drops every other symbol's order history,
        and in LIVE those engine positions then read as the user's own (no
        stop-loss, no close rule). It is still saved, since refusing could
        lose the pending row of an order just sent and invite a duplicate
        entry, but first the file is copied to live_state.json.unread-<time>
        next to it, and the save is logged as an error and sent to the
        owner once. The mark travels with the map, so this covers every
        save path."""
        if not self._daytrade_state_visible():
            # Never let a non-admin request write (and so wipe) the shared file.
            raise RuntimeError("단타 상태는 관리자만 변경할 수 있습니다.")
        unread = _state_unread(payload)
        kept = None
        with self._global_lock("state_io"):
            fs = self._fs()
            fs.makedirs(self._data_root())
            if unread:
                kept = self._keep_unread_state_file(fs)
            try:
                replace_error = self._write_state_file(fs, payload)
            except Exception as exc:
                kept_save = getattr(exc, "state_kept_path", "")
                if kept_save:
                    try:
                        self._append_runtime_log(
                            "error",
                            f"단타 장부 저장이 실패했습니다(파일 교체와 직접 덮어쓰기 모두 실패). 장부가 비었을 수 있습니다. "
                            f"이번 저장 내용은 {os.path.basename(kept_save)}에 남겼습니다: {str(exc)[:160]}",
                            market="KS", dedup_sec=0, meta={"kept_save": kept_save})
                    except Exception:
                        pass
                if unread:
                    self._report_unread_state_save(payload, kept, error=exc)
                raise
        if unread:
            self._report_unread_state_save(payload, kept)
        if replace_error is not None:
            try:
                self._append_runtime_log(
                    "warning",
                    f"단타 장부 파일 교체가 {self._STATE_REPLACE_ATTEMPTS}번 거부되어 기존 방식(파일 직접 덮어쓰기)으로 "
                    f"저장했습니다. 다른 프로세스가 파일을 열고 있었을 수 있습니다: {str(replace_error)[:160]}",
                    market="KS", dedup_sec=300)
            except Exception:
                pass

    def _write_state_file(self, fs, payload, sleep=None):
        """Write the ledger atomically: a temporary file in the same folder,
        flushed and fsynced, then os.replace() over live_state.json.

        season's fs.write.json empties the file and then writes it; a crash
        or a full disk in between left a broken ledger, which reads as
        unread. The text is fs.write.json's (indent 4, ASCII), so every
        reader is unchanged. Windows refuses the replace while another
        process holds the file open (a reader, antivirus, the indexer): a few
        short retries, then the old in-place write, so the save is not lost.
        Returns the last replace error when that fallback was used, else
        None. If the in-place write fails too, the temporary file (this save,
        whole) is kept as live_state.json.unsaved-<time> and the error,
        carrying state_kept_path, is raised. A payload that is not JSON
        fails before any file is touched."""
        sleep = sleep or _clock.sleep
        rel_path = self._state_path()
        text = json.dumps(payload, default=_state_json_default, indent=4)
        path = fs.abspath(rel_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        leave_tmp = False
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            replace_error = None
            for attempt in range(self._STATE_REPLACE_ATTEMPTS):
                try:
                    os.replace(tmp, path)
                    return None
                except OSError as exc:
                    replace_error = exc
                    if attempt < self._STATE_REPLACE_ATTEMPTS - 1:
                        sleep(self._STATE_REPLACE_DELAY_SEC * (attempt + 1))
            try:
                fs.write.json(rel_path, payload)
            except Exception as exc:
                # The in-place write may have emptied the ledger; the
                # temporary file holds this save whole. Keep it under its
                # own name (the next save reuses the temporary name).
                kept_path = self._keep_unsaved_state_file(tmp, path)
                leave_tmp = bool(kept_path) and kept_path == tmp
                try:
                    exc.state_kept_path = kept_path
                except Exception:
                    pass
                raise
            return replace_error
        finally:
            if not leave_tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _keep_unsaved_state_file(self, tmp, path):
        """Move a fully written temporary ledger that could not be put in
        place to live_state.json.unsaved-<YYYYMMDD-HHMMSS>, for recovery.
        Returns its path, or the temporary path left as it is when the move
        fails, or "" when there is no such file."""
        if not os.path.exists(tmp):
            return ""
        try:
            stamp = self._now().strftime("%Y%m%d-%H%M%S")
            target = f"{path}.unsaved-{stamp}"
            serial = 1
            while os.path.exists(target):
                serial += 1
                target = f"{path}.unsaved-{stamp}-{serial}"
            os.replace(tmp, target)
            return target
        except Exception:
            return tmp

    def _keep_unread_state_file(self, fs):
        """Copy the ledger file that could not be read to
        live_state.json.unread-<YYYYMMDD-HHMMSS> in the same folder, before a
        save replaces it. A copy, not a move: until the save's replace the
        original stays where it is. Returns {"path", "error"}."""
        try:
            path = fs.abspath(self._state_path())
            if not os.path.isfile(path):
                return {"path": "", "error": "파일 없음"}
            stamp = self._now().strftime("%Y%m%d-%H%M%S")
            target = f"{path}.unread-{stamp}"
            serial = 1
            while os.path.exists(target):
                serial += 1
                target = f"{path}.unread-{stamp}-{serial}"
            shutil.copy2(path, target)
            return {"path": target, "error": ""}
        except Exception as exc:
            return {"path": "", "error": str(exc)[:160] or type(exc).__name__}

    def _report_unread_state_save(self, payload, kept, error=None):
        """One error log and one owner alert per save over an unreadable
        ledger. Best effort; display only."""
        kept = kept or {}
        keys = sorted(str(key) for key in (payload or {}).keys())
        shown = ", ".join(keys[:10]) + (f" 외 {len(keys) - 10}개" if len(keys) > 10 else "")
        if kept.get("path"):
            kept_text = f"기존 파일은 {os.path.basename(kept['path'])}(으)로 보관했습니다"
        else:
            kept_text = f"기존 파일을 보관하지 못했습니다({kept.get('error') or '사유 불명'})"
        if error is not None:
            result_text = f"저장도 실패했습니다: {str(error)[:120]}"
        else:
            result_text = f"이번 저장에 담긴 종목은 {shown or '없음'}뿐입니다"
        message = (f"단타 장부(live_state.json)를 읽지 못한 채 저장했습니다. {kept_text}. {result_text}. "
                   "다른 종목의 엔진 주문 이력이 빠졌을 수 있어, 엔진이 산 주식도 개인 보유로 분류되어 "
                   "자동 손절·장마감 정리에서 빠질 수 있습니다. 보관 파일과 비교해 장부를 복구하세요.")
        try:
            self._append_runtime_log("error", message, market="KS", dedup_sec=0,
                                     meta={"ledger_unread": True, "kept": kept.get("path", ""),
                                           "kept_error": kept.get("error", ""), "saved_keys": keys[:20],
                                           "save_error": str(error)[:200] if error is not None else ""})
        except Exception:
            pass
        self._notify_owner(message, market="KS")

    def _now(self):
        return _TIME.now()

    def _timestamp(self):
        return self._now().strftime("%Y-%m-%d %H:%M:%S")

    def _today_open_kst(self, market="KS"):
        now = self._now()
        if self._is_us_market(market):
            return now.replace(hour=22, minute=30, second=0, microsecond=0)
        return now.replace(hour=9, minute=0, second=0, microsecond=0)

    def _today_close_kst(self, market="KS"):
        now = self._now()
        if self._is_us_market(market):
            return now.replace(hour=5, minute=0, second=0, microsecond=0) + datetime.timedelta(days=1 if now.hour >= 9 else 0)
        return now.replace(hour=15, minute=30, second=0, microsecond=0)

    def _minutes_since_market_open(self, market="KS"):
        opened_at = self._today_open_kst(market=market)
        return int((self._now() - opened_at).total_seconds() // 60)

    def _normalize_display_timestamp(self, value=""):
        text = str(value or "").strip()
        if text == "":
            return ""
        return _TIME.normalize(text)

    def _seconds_since_timestamp(self, value=""):
        text = str(value or "").strip()
        if text == "":
            return None
        parsed = _TIME.to_kst(text)
        if parsed is None:
            return None
        return max(0.0, (self._now() - parsed).total_seconds())

    def _reentry_cooldown_status(self, state, profile, market="KS"):
        state = state or {}
        profile = profile or {}
        if self._safe_int(state.get("position_qty", 0), 0) > 0:
            return {
                "active": False,
                "remaining_sec": 0,
                "cooldown_sec": 0,
                "elapsed_sec": 0,
                "action": "",
                "timestamp": "",
                "reason": "",
            }

        exit_action = str(state.get("last_exit_action", "") or state.get("last_signal", "") or "").upper().strip()
        exit_timestamp = str(state.get("last_manual_exit_at", "") or state.get("last_exit_watch_at", "") or "").strip()

        if exit_timestamp == "":
            for order in reversed(list(state.get("orders", []) or [])):
                order_action = str(order.get("action", "") or "").upper().strip()
                if order_action.startswith("SELL") is False:
                    continue
                if exit_action == "":
                    exit_action = order_action
                exit_timestamp = str(order.get("timestamp", "") or "").strip()
                if exit_timestamp != "":
                    break

        if exit_action.startswith("SELL") is False:
            return {
                "active": False,
                "remaining_sec": 0,
                "cooldown_sec": 0,
                "elapsed_sec": 0,
                "action": exit_action,
                "timestamp": exit_timestamp,
                "reason": "",
            }

        base_cooldown = self._safe_int(
            profile.get("reentry_cooldown_sec", self._config("daytrade_reentry_cooldown_sec", "1800")),
            1800,
        )
        if "STOP" in exit_action:
            cooldown_sec = max(
                base_cooldown,
                self._safe_int(
                    profile.get("stop_reentry_cooldown_sec", self._config("daytrade_stop_reentry_cooldown_sec", "3600")),
                    3600,
                ),
            )
        elif "MANUAL" in exit_action:
            cooldown_sec = max(
                base_cooldown,
                self._safe_int(
                    profile.get("manual_reentry_cooldown_sec", self._config("daytrade_manual_reentry_cooldown_sec", "1800")),
                    1800,
                ),
            )
        else:
            cooldown_sec = max(0, base_cooldown)

        elapsed_sec = self._seconds_since_timestamp(exit_timestamp)
        if elapsed_sec is None or cooldown_sec <= 0:
            return {
                "active": False,
                "remaining_sec": 0,
                "cooldown_sec": cooldown_sec,
                "elapsed_sec": 0,
                "action": exit_action,
                "timestamp": exit_timestamp,
                "reason": "",
            }

        remaining_sec = max(0, int(round(cooldown_sec - elapsed_sec)))
        active = remaining_sec > 0
        reason = ""
        same_day_stop_block = bool(profile.get("stop_reentry_same_day_block", False))
        exit_day = self._date_compact(exit_timestamp)
        today_day = self._now().strftime("%Y%m%d")
        if same_day_stop_block and "STOP" in exit_action and exit_day != "" and exit_day == today_day:
            session_end = self._today_close_kst(market=market)
            block_remaining = max(0, int((session_end - self._now()).total_seconds())) if session_end else 0
            return {
                "active": True,
                "remaining_sec": block_remaining,
                "cooldown_sec": max(int(cooldown_sec), block_remaining),
                "elapsed_sec": int(round(elapsed_sec)),
                "action": exit_action,
                "timestamp": exit_timestamp,
                "reason": "당일 손절 종목은 같은 거래일 재진입을 차단합니다.",
            }
        if active:
            reason = f"최근 {exit_action} 이후 재진입 쿨다운 {remaining_sec}초 남음"

        return {
            "active": active,
            "remaining_sec": remaining_sec,
            "cooldown_sec": int(cooldown_sec),
            "elapsed_sec": int(round(elapsed_sec)),
            "action": exit_action,
            "timestamp": exit_timestamp,
            "reason": reason,
        }

    def _profit_reentry_guard(self, state, profile, current_price=0, trigger_price=0):
        state = state or {}
        profile = profile or {}
        if self._safe_int(state.get("position_qty", 0), 0) > 0:
            return {
                "active": False,
                "required_price": 0,
                "last_exit_price": 0,
                "min_pullback_pct": 0,
                "reason": "",
            }

        exit_action = str(state.get("last_exit_action", "") or state.get("last_signal", "") or "").upper().strip()
        if exit_action not in ["SELL_FULL", "SELL_RECENT", "SELL_RESCUE", "SELL_PARTIAL"]:
            return {
                "active": False,
                "required_price": 0,
                "last_exit_price": 0,
                "min_pullback_pct": 0,
                "reason": "",
            }

        last_exit_price = self._safe_float(state.get("last_exit_price", 0), 0)
        if last_exit_price <= 0:
            return {
                "active": False,
                "required_price": 0,
                "last_exit_price": 0,
                "min_pullback_pct": 0,
                "reason": "",
            }

        min_pullback_pct = max(
            self._safe_float(profile.get("profit_reentry_min_pullback_pct", 0.7), 0.7),
            0.25,
        )
        price_cap = last_exit_price * (1 - min_pullback_pct / 100)
        if trigger_price > 0 and price_cap >= trigger_price:
            return {
                "active": False,
                "required_price": round(trigger_price, 4),
                "last_exit_price": round(last_exit_price, 4),
                "min_pullback_pct": round(min_pullback_pct, 4),
                "reason": "",
            }

        active = current_price > 0 and price_cap > 0 and current_price > price_cap
        reason = ""
        if active:
            reason = f"직전 익절가 ₩{round(last_exit_price):,} 대비 최소 -{min_pullback_pct:.2f}% 눌림(₩{round(price_cap):,} 이하) 확인 후 재진입"

        return {
            "active": active,
            "required_price": round(price_cap, 4),
            "last_exit_price": round(last_exit_price, 4),
            "min_pullback_pct": round(min_pullback_pct, 4),
            "reason": reason,
        }

    def _is_obsolete_seed_error(self, message=""):
        text = str(message or "")
        return ("여유 시드 한도" in text) or ("현재 단타 사용 중 자금" in text)

    def _normalize_display_message(self, message=""):
        text = str(message or "")
        if self._is_obsolete_seed_error(text):
            return f"[구형 로그] {text} → 현재는 평가손익이 아니라 원가 기준 시드로 계산합니다."
        return text

    def _normalize_display_log_item(self, item):
        payload = dict(item or {})
        payload["timestamp"] = self._normalize_display_timestamp(payload.get("timestamp", ""))
        payload["message"] = self._normalize_display_message(payload.get("message", ""))
        return payload

    def _date_compact(self, value=""):
        text = str(value or "").strip()
        if text == "":
            return ""
        return text.replace("-", "")[:8]

    def _date_display(self, value=""):
        text = self._date_compact(value)
        if len(text) != 8:
            return str(value or "")
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"

    def _volume_breakout_signal_bar(self, session, bar, profile, current_price):
        """The newest closed bar meeting the backtest entry rule, or None.

        The live check runs every few minutes, so a breakout on any closed bar
        of the last daytrade_signal_lookback_bars minutes still counts while
        the price is within daytrade_signal_max_chase_pct of that bar's close
        and above its VWAP. Older bars never count, so delayed data cannot
        trigger a stale entry. Without session bars, the snapshot bar at the
        current price is judged as before.
        """
        profile = profile or {}
        threshold = self._safe_float(profile.get("breakout_volume_ratio", 1.2), 1.2)

        def fires(row):
            close = self._safe_float(row.get("close", 0), 0)
            return (close > 0
                    and self._safe_float(row.get("volume_surge_ratio", 0), 0) >= threshold
                    and close >= self._safe_float(row.get("breakout_high_20", 0), 0) * 0.998
                    and close >= self._safe_float(row.get("vwap", 0), 0) * 0.995)

        rows = list((session or {}).get("bars", []) or [])
        if not rows:
            row = {**(bar or {}), "close": current_price}
            return row if fires(row) else None
        lookback = max(1, min(15, self._safe_int(self._config("daytrade_signal_lookback_bars", "5"), 5)))
        chase_pct = max(0.0, min(2.0, self._safe_float(self._config("daytrade_signal_max_chase_pct", "0.3"), 0.3)))
        now = self._now()
        for row in reversed(rows):
            try:
                age_min = (now - datetime.datetime.strptime(str(row.get("timestamp", ""))[:16], "%Y-%m-%d %H:%M")).total_seconds() / 60
            except Exception:
                continue
            if age_min < 1:
                continue  # still forming
            if age_min > lookback + 1:
                break
            close = self._safe_float(row.get("close", 0), 0)
            if (fires(row) and current_price <= close * (1 + chase_pct / 100)
                    and current_price >= self._safe_float(row.get("vwap", 0), 0) * 0.995):
                return row
        return None

    # Direction ETFs and the index each one follows, per market.
    _REGIME_TREND_STRATEGY = "paper_regime_trend"
    _REGIME_TREND_ETFS = {
        "114800": ("BEAR", "069500"), "252670": ("BEAR", "069500"), "251340": ("BEAR", "229200"),
        "122630": ("BULL", "069500"), "233740": ("BULL", "229200"),
    }
    _US_REGIME_TREND_ETFS = {
        "SQQQ": ("BEAR", "QQQ"), "PSQ": ("BEAR", "QQQ"), "SH": ("BEAR", "SPY"), "SPXU": ("BEAR", "SPY"),
        "SOXS": ("BEAR", "SOXX"), "QLD": ("BULL", "QQQ"), "SSO": ("BULL", "SPY"), "USD": ("BULL", "SOXX"),
    }

    def _regime_trend_pairs(self, market="KS"):
        if self._is_us_market(market):
            return self._US_REGIME_TREND_ETFS
        extras = self._regime_trend_extra_etfs()
        return {**self._REGIME_TREND_ETFS, **extras} if extras else self._REGIME_TREND_ETFS

    def _regime_trend_extra_etfs(self):
        """PAPER-only trial ETFs: daytrade_regime_trend_extra_etfs="CODE:SIDE:PROXY,...".

        10-21: PLUS K방산 (449450) was the only sector ETF up in both halves of
        a 60-day replay (+6.5% / +4.1%, 22-29 trades), so it trades on PAPER
        with itself as the trend proxy before anything reaches LIVE."""
        if not _PAPER_MODE:
            return {}
        extras = {}
        for item in str(self._config("daytrade_regime_trend_extra_etfs", "") or "").split(","):
            parts = [part.strip().upper() for part in item.split(":")]
            if len(parts) == 3 and parts[1] in ("BULL", "BEAR") and parts[0].isalnum() and parts[2].isalnum():
                extras[parts[0]] = (parts[1], parts[2])
        return extras

    def _regime_trend_market(self, symbol):
        symbol = str(symbol or "").strip().upper()
        if symbol in self._regime_trend_pairs("KS"):
            return "KS"
        if symbol in self._US_REGIME_TREND_ETFS:
            return "US"
        return ""

    def _regime_trend_enabled(self, market="KS"):
        if not _PAPER_MODE:
            # 10-19: the user asked to run the KS trend rule on LIVE with a
            # small seed. Opt-in per config; US stays PAPER-only.
            if self._is_us_market(market):
                return False
            value = str(self._config("daytrade_live_regime_trend_enabled", "false") or "false").strip().lower()
            return value in ("1", "true", "yes", "on")
        key = "daytrade_paper_us_regime_trend_enabled" if self._is_us_market(market) else "daytrade_paper_regime_trend_enabled"
        value = str(self._config(key, "true") or "true").strip().lower()
        return value in ("1", "true", "yes", "on")

    def _regime_trend_sides(self, market="KS"):
        """Which ETF sides may open: "BULL,BEAR" by default.

        10-16: over 07-24..10-15 the US inverse side lost 33.7% while the
        long side made 11.2%, so US can be limited to BULL by config."""
        prefix = "daytrade_regime_trend_us_" if self._is_us_market(market) else "daytrade_regime_trend_"
        raw = str(self._config(prefix + "sides", "BULL,BEAR") or "BULL,BEAR").upper()
        sides = {item.strip() for item in raw.split(",") if item.strip() in ("BULL", "BEAR")}
        return sides or {"BULL", "BEAR"}

    def _regime_trend_params(self, market="KS", config=None):
        """The rule values in force, from the stored settings. `config` is
        only for regime_trend_rules_status, which passes a reader that answers
        every key with its default to show the code defaults; the signal and
        order paths never pass it."""
        cfg = config or self._config
        us = self._is_us_market(market)
        prefix = "daytrade_regime_trend_us_" if us else "daytrade_regime_trend_"
        return {
            "move_pct": max(0.2, min(5.0, self._safe_float(cfg(prefix + "move_pct", "1.0"), 1.0))),
            "stop_pct": max(0.5, min(5.0, self._safe_float(cfg(prefix + "stop_pct", "1.5"), 1.5))),
            # "vwap": the trend ends when the index crosses back over its VWAP.
            # "open": hold until the index is back through its day open (the
            # whole move is gone). 10-20, 60 days of 5m bars, one entry per
            # ETF per day, -2.5% stop: +63.9% vs +35.2% (H1 +53.1/+22.6, H2
            # +10.9/+12.6), worst day -11.7% vs -7.4%; last 8 days +7.7 vs +1.7.
            "exit_mode": "open" if str(cfg(prefix + "exit_mode", "vwap") or "vwap").strip().lower() == "open" else "vwap",
            # KS in KST from 30 minutes after the open; US in ET likewise.
            "start": str(cfg(prefix + "start", "10:00" if us else "09:30") or ("10:00" if us else "09:30")),
            "end": self._session_entry_end(prefix, us),
            "cooldown_min": max(0, self._safe_int(cfg(prefix + "cooldown_min", "10"), 10)),
            # 10-21, a year of KIS 1m bars (2025-10-16..2026-10-20, 613 trades):
            # the 09:15 rule made +14.1% on the seed (quarters -5.6/0.0/-6.1/
            # +28.9). Entries from 10:00 and no new entries on days the index
            # gapped up >= 1%: +35.5%, max drawdown -18.9% -> -13.1%, quarters
            # -3.5/+11.5/+12.8/+11.6. Gap-up days fade after the open.
            "skip_gap_up_pct": max(0.0, self._safe_float(cfg(prefix + "skip_gap_up_pct", "0"), 0)),
            # 10-22, same year: entries after the index had already moved more
            # than 3% from its open averaged -1.02% (25 trades, 28% wins); with
            # no entries beyond 2.5%: +54.0% -> +59.6%, max drawdown -10.9% ->
            # -7.4%, both half-years better. 0 = no cap.
            "max_move_pct": max(0.0, self._safe_float(cfg(prefix + "max_move_pct", "0"), 0)),
            # 10-21, same year: on gap-up days the leverage side still made
            # money when it caught the morning continuation (from 09:15: +21.0%
            # on the seed over 81 trades; 09:05-09:25 starts +10.8..+21.0%;
            # from 09:30 or later ~0), while the inverse side lost. With it:
            # +33.0% -> +54.0%, max drawdown -13.9% -> -10.9%. Blank = skip.
            "gap_up_bull_start": str(cfg(prefix + "gap_up_bull_start", "") or "").strip(),
            # A stop-loss shuts the ETF for the rest of its session (12 h covers
            # either market's day without reaching the next one).
            "stop_block_hours": max(0, self._safe_int(cfg(prefix + "stop_block_hours", "12"), 12)),
            "reversal_block": str(cfg(prefix + "reversal_block", "false") or "false").strip().lower() in ("1", "true", "yes", "on"),
        }

    def _session_entry_end(self, prefix, us):
        """Last entry time (HH:MM, the market's own clock). On a US early
        close it is capped an hour before the close (12:00 ET for 13:00):
        entries until 15:00 would come after the close. A configured earlier
        end stays; ordinary days are unchanged."""
        end = str(self._config(prefix + "end", "15:00" if us else "14:30") or ("15:00" if us else "14:30"))
        shift = self._us_close_shift_minutes() if us else 0
        if shift <= 0:
            return end
        cap = 16 * 60 - shift - 60
        value = self._hhmm_minutes(end)
        minutes = cap if value is None else min(value, cap)
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    # 12-16: the seven settings the October research fixed for the KS rule.
    # They fell out of trading_config in the 11-08/09 Windows move and the
    # rule ran on code defaults (move 1.0, stop 1.5, exit vwap, start 09:30)
    # for over a month unnoticed. A key missing from the DB (or stored blank)
    # is reported as running on its code default: a runtime log line and a
    # warning on /daytrade. Display and logging only: nothing here changes a
    # signal or an order.
    _REGIME_TREND_CORE_RULES = (
        ("move_pct", "추세 기준"),
        ("exit_mode", "청산 방식"),
        ("stop_pct", "손절"),
        ("start", "진입 시작"),
        ("skip_gap_up_pct", "갭상승 쉬기"),
        ("gap_up_bull_start", "갭상승일 롱 시작"),
        ("max_move_pct", "추격 상한"),
    )
    # Last rule line written per data root and market: (session date, values).
    _REGIME_RULES_NOTE_STATE = sys.__dict__.setdefault("_stock8_regime_rules_note", {})

    @staticmethod
    def _regime_rule_display(name, value):
        if name == "move_pct":
            return f"±{value:g}%"
        if name == "stop_pct":
            return f"-{value:g}%"
        if name == "exit_mode":
            return "open (지수 시가 복귀)" if value == "open" else "vwap (지수 VWAP 복귀)"
        if name == "skip_gap_up_pct":
            return f"{value:g}% 이상이면 쉬기" if value > 0 else "끔"
        if name == "max_move_pct":
            return f"{value:g}%" if value > 0 else "없음"
        if name == "gap_up_bull_start":
            return value or "없음 (갭상승일 쉬기)"
        return str(value)

    def regime_trend_rules_status(self, market="KS"):
        """Read-only: the direction-trend rule values in force and, per core
        setting, whether it came from the DB or the code default."""
        market = "US" if self._is_us_market(market) else "KS"
        prefix = "daytrade_regime_trend_us_" if market == "US" else "daytrade_regime_trend_"
        applied = self._regime_trend_params(market)
        defaults = self._regime_trend_params(market, config=lambda key, default="": default)
        rules, missing = [], []
        for name, label in self._REGIME_TREND_CORE_RULES:
            key = prefix + name
            raw = self._config(key, None)
            from_db = raw is not None and str(raw).strip() != ""
            if not from_db:
                missing.append(key)
            rules.append({
                "name": name, "key": key, "label": label,
                "value": applied[name], "display": self._regime_rule_display(name, applied[name]),
                "source": "db" if from_db else "default",
                "default_display": self._regime_rule_display(name, defaults[name]),
            })
        title = "방향추세(" + ("미국" if market == "US" else "국내") + ")"
        summary = title + " 적용 규칙 · " + " · ".join(
            f"{rule['label']} {rule['display']}[{'DB' if rule['source'] == 'db' else '기본값'}]" for rule in rules)
        warning = ""
        if missing:
            warning = (f"{title} 핵심 설정 {len(missing)}개가 DB에 없어 코드 기본값으로 동작 중: "
                       + ", ".join(f"{rule['key']}={rule['default_display']}" for rule in rules if rule["source"] == "default"))
        return {
            "market": market,
            "enabled": bool(self._regime_trend_enabled(market)),
            "rules": rules,
            "end": applied.get("end", ""),
            "missing_keys": missing,
            "missing_count": len(missing),
            "summary": summary,
            "warning": warning,
        }

    def _note_regime_trend_rules(self, market="KS"):
        """Log the rule values once per session day, and again when they
        change. A failure here never reaches the auto cycle."""
        try:
            status = self.regime_trend_rules_status(market)
            if not status["enabled"]:
                return
            market = status["market"]
            signature = (self._regime_trend_clock(market)[0],
                         tuple((rule["key"], str(rule["value"]), rule["source"]) for rule in status["rules"]))
            state_key = f"{self._data_root()}|{market}"
            if self._REGIME_RULES_NOTE_STATE.get(state_key) == signature:
                return
            meta = {"rules": {rule["key"]: {"value": rule["value"], "source": rule["source"]} for rule in status["rules"]},
                    "missing_keys": status["missing_keys"]}
            self._append_runtime_log("info", status["summary"], strategy_id=self._REGIME_TREND_STRATEGY,
                                     meta=meta, dedup_sec=0, market=market)
            if status["missing_keys"]:
                self._append_runtime_log("warning", status["warning"], strategy_id=self._REGIME_TREND_STRATEGY,
                                         meta=meta, dedup_sec=0, market=market)
            self._REGIME_RULES_NOTE_STATE[state_key] = signature
        except Exception:
            pass

    def _regime_trend_clock(self, market="KS"):
        """(session date, HH:MM) on the market's own clock: KST for KS, ET for US."""
        now = self._now()
        if not self._is_us_market(market):
            return now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
        et = None
        if ZoneInfo is not None:
            try:
                aware = now if now.tzinfo else now.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                et = aware.astimezone(ZoneInfo("America/New_York"))
            except Exception:
                et = None
        if et is None:
            et = now - datetime.timedelta(hours=13 if self._is_us_dst() else 14)
        return self._us_session_date(now), et.strftime("%H:%M")

    def _regime_signal_bar_minutes(self, market="KS"):
        """Bar size the index view is judged on (0 = the live price).

        10-20 LIVE: 252670 bought 09:29:50 and sold 09:30:53 on a momentary
        VWAP touch. The rule was validated on closed 5-minute bars, but live
        checked the price every ~15 s. Over 10-08..10-20 the same rule made
        -4.9% judged on 1-minute closes and +9.4% on 5-minute closes; over 60
        days, buffers or extra confirmation on 5-minute closes only cost
        (+32.3% -> +17~29%). KS only: US bar timestamps were not checked."""
        if self._is_us_market(market):
            return 0
        return max(0, min(30, self._safe_int(self._config("daytrade_regime_trend_signal_bar_min", "5"), 5)))

    # Bars fetched at least this long after their bucket ended count as final
    # (the local clock and KIS's minute aggregation may trail by a second or
    # two; 12-02 the closed bucket sat 3.9 won under its VWAP).
    _REGIME_BAR_SETTLE_SEC = 3
    # The process-level snapshot cache of _latest_snapshot.
    _SNAPSHOT_CACHE_KEY = "_trading_snapshot_cache_v3"

    @staticmethod
    def _regime_fetched_second(fetched_at, today):
        """Second of `today` (market clock, KS = KST) the bars were fetched;
        -1 when unknown or not today."""
        if isinstance(fetched_at, datetime.datetime):
            fetched_at = fetched_at.strftime("%Y-%m-%d %H:%M:%S")
        text = str(fetched_at or "")
        if len(text) < 19 or text[:10] != str(today or "")[:10]:
            return -1
        try:
            return int(text[11:13]) * 3600 + int(text[14:16]) * 60 + int(text[17:19])
        except ValueError:
            return -1

    def _regime_closed_bar(self, bars, market, minutes, fetched_at=None):
        """The last 1-minute bar of the newest *complete* `minutes` bucket.

        Session bars carry the cumulative VWAP, so its close/vwap are the
        bucket's. KIS's newest minute bar is still forming, so a bucket counts
        as closed only when
          - a bar from a later minute is in the data, or
          - its last minute is in the data and the bars were fetched after
            the bucket ended (`fetched_at`, set by _latest_snapshot, plus
            _REGIME_BAR_SETTLE_SEC).
        10-20 11:40: the session (reused up to 180 s) ended at 11:37, the
        half-built 11:35 bucket was taken as closed, and 114800 was sold 75 s
        after its entry. 12-02 10:10:46 LIVE: the 229200 session fetched at
        10:09:31 ended with the 10:09 bar still forming (12,420, above VWAP);
        "its last minute is in the data" took the 10:05 bucket as closed, so
        233740 was held at "+1.22% · VWAP 위" and stopped out at 10:12:07. The
        finished 10:09 bar closed at 12,405, under its VWAP of 12,408.9 (PAPER,
        on fresh bars, sold at 10:10:32). Without a fetch time (or on the US
        clock) only a later bar closes a bucket. None when bars carry no time."""
        today, now_hm = self._regime_trend_clock(market)
        try:
            now_bucket = (int(now_hm[:2]) * 60 + int(now_hm[3:5])) // minutes
        except ValueError:
            return None
        fetched_second = -1 if self._is_us_market(market) else self._regime_fetched_second(fetched_at, today)
        last_of_bucket, latest_bucket, timed = {}, -1, False
        for row in bars:
            stamp = str(row.get("time") or "") or str(row.get("timestamp") or "")[11:16]
            if len(stamp) < 5 or stamp[2] != ":":
                continue
            timed = True
            minute = int(stamp[:2]) * 60 + int(stamp[3:5])
            bucket = minute // minutes
            latest_bucket = max(latest_bucket, bucket)
            if bucket < now_bucket:
                last_of_bucket[bucket] = (minute, row)
        if not timed:
            return None
        for bucket in sorted(last_of_bucket, reverse=True):
            minute, row = last_of_bucket[bucket]
            if latest_bucket > bucket:
                return row
            bucket_end = (bucket + 1) * minutes * 60
            if minute % minutes == minutes - 1 and fetched_second >= bucket_end + self._REGIME_BAR_SETTLE_SEC:
                return row
        return None

    def _expire_index_bars_before_bucket(self, proxy, market, minutes):
        """Drop the cached index dataset when it was fetched before the newest
        `minutes` bucket ended, so this pass fetches the finished bucket.

        _latest_snapshot reuses a dataset for up to 180 s. 12-02 LIVE: the
        229200 bars fetched at 10:09:31 were still in use at 10:10:46, and
        only a fresh fetch shows the finished 10:09 bar. Once per bucket per
        index (the refetched dataset is newer than the bucket end). KS only;
        US judges the live price. True when the entry was dropped."""
        if minutes <= 0 or self._is_us_market(market):
            return False
        try:
            now = self._now()
            minute_of_day = now.hour * 60 + now.minute
            settled = now.replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(
                minutes=minute_of_day // minutes * minutes, seconds=self._REGIME_BAR_SETTLE_SEC)
            if now < settled:
                return False
            cache = getattr(sys, self._SNAPSHOT_CACHE_KEY, None)
            key = f"{proxy}.{market}"
            entry = cache.get(key) if isinstance(cache, dict) else None
            if not isinstance(entry, dict):
                return False
            fetched = entry.get("dataset_ts", entry.get("ts"))
            if fetched is None or fetched >= settled:
                return False
            cache.pop(key, None)
            return True
        except Exception:
            return False

    def _regime_trend_view(self, symbol, market=None):
        """Where the index behind a direction ETF stands: move from its open and
        side of its VWAP. A BEAR ETF trends while the index is below its VWAP
        and down move_pct or more; a BULL ETF is the mirror image."""
        market = market or self._regime_trend_market(symbol) or "KS"
        side, proxy = self._regime_trend_pairs(market)[str(symbol).strip().upper()]
        params = self._regime_trend_params(market)
        view = {"side": side, "proxy": proxy, "ok": False, "trend": False, "reversed": False}
        minutes = self._regime_signal_bar_minutes(market)
        self._expire_index_bars_before_bucket(proxy, market, minutes)
        try:
            session, bar = self._latest_snapshot(proxy, market=market)
        except Exception as exc:
            return {**view, "reason": f"지수 {proxy} 시세 조회 실패: {exc}"}
        bars = list((session or {}).get("bars", []) or [])
        # 11-09 11:59, 11-27 13:05, 12-01 12:37 PAPER: the index minute
        # dataset failed (12-01 log: "069500 라이브 분봉 fallback: 069500.KS의
        # 분봉 데이터를 찾을 수 없습니다.") and _latest_snapshot fell back to a
        # one-bar session whose "vwap" is max(previous close, open, state
        # anchor, price at that moment). On an up day that is the price when
        # the fallback was built; the session is reused for up to 180 s with
        # only the price refreshed, so the first small dip read "VWAP 아래"
        # and 122630 was sold while the real 5-minute close was +3.80% over a
        # VWAP of 74,702. There is no VWAP here: no trend and no VWAP
        # reversal. The ETF's own stop-loss and the close flatten still run.
        if (session or {}).get("fallback") or (bar or {}).get("intraday_unavailable") \
                or any((row or {}).get("intraday_unavailable") for row in bars):
            return self._regime_fallback_view(view, proxy, bar or {}, params)
        today = self._regime_trend_clock(market)[0]
        if not bars or str((session or {}).get("date", ""))[:10] != today:
            return {**view, "reason": f"지수 {proxy} 오늘 분봉 미수신"}
        day_open = self._safe_float(bars[0].get("open", 0), 0) or self._safe_float(bars[0].get("close", 0), 0)
        close = self._safe_float((bar or {}).get("close", 0), 0)
        vwap = self._safe_float((bar or {}).get("vwap", 0), 0)
        # The official previous close (KIS quote) first: earlier sessions come
        # from Yahoo bars that stop at 15:00, before the closing auction.
        prev_close = self._safe_float((bar or {}).get("quote_prev_close", 0), 0) or self._safe_float((session or {}).get("prev_close", 0), 0)
        gap_pct = round((day_open / prev_close - 1) * 100, 3) if prev_close > 0 and day_open > 0 else None
        if minutes > 0:
            closed = self._regime_closed_bar(bars, market, minutes, fetched_at=(session or {}).get("fetched_at"))
            if closed is not None and self._safe_float(closed.get("vwap", 0), 0) > 0:
                close = self._safe_float(closed.get("close", 0), 0)
                vwap = self._safe_float(closed.get("vwap", 0), 0)
        if min(day_open, close, vwap) <= 0:
            return {**view, "reason": f"지수 {proxy} 시가/VWAP 확인 불가"}
        move = (close / day_open - 1) * 100
        below = close < vwap
        if side == "BEAR":
            trend, reversed_ = below and move <= -params["move_pct"], not below
        else:
            trend, reversed_ = (not below) and move >= params["move_pct"], below
        if params.get("exit_mode") == "open":
            reversed_ = move > 0 if side == "BEAR" else move < 0
        # 10-21 PAPER 12:37: the KIS minute fetch hit the shared call limit and
        # the index fell back to Yahoo bars (about 20 minutes late). Exits may
        # still use them (stops run on the live quote), new entries may not.
        stale = (not self._is_us_market(market)
                 and str(self._config("daytrade_ks_kis_minute_bars", "true") or "true").strip().lower() in ("1", "true", "yes", "on")
                 and str((bars[-1] or {}).get("bar_source", "") or "") != "kis_minute")
        return {**view, "ok": True, "trend": trend, "reversed": reversed_, "move_pct": round(move, 3), "stale": stale,
                "gap_pct": gap_pct,
                "proxy_close": close, "proxy_vwap": round(vwap, 4), "proxy_open": day_open,
                "reason": f"지수 {proxy} {move:+.2f}% · VWAP {'아래' if below else '위'}"}

    def _regime_fallback_view(self, view, proxy, bar, params):
        """The index view on a fallback snapshot (no minute bars).

        vwap mode: no call at all. open mode: its exit needs only the day
        open and the price, and both are real when the KIS quote answered
        (quote_open > 0 and a live quote source; a stale or state-only price
        holds). Judged on the live price, it can only end a hold: trend stays
        False and stale True, so it never opens one."""
        hold = {**view, "fallback": True,
                "reason": f"지수 {proxy} 분봉 미수신(현재가 대체) — VWAP 판정 보류 (손절·장마감 정리만)"}
        if params.get("exit_mode") != "open":
            return hold
        day_open = self._safe_float(bar.get("quote_open", 0), 0)
        close = self._safe_float(bar.get("close", 0), 0)
        if day_open <= 0 or close <= 0 or str(bar.get("price_source", "") or "") not in ("kis_domestic_quote", "kis_overseas_quote"):
            return {**hold, "reason": f"지수 {proxy} 분봉·시세 미확인(대체) — 시가 복귀 판정 보류 (손절·장마감 정리만)"}
        move = (close / day_open - 1) * 100
        reversed_ = move > 0 if view["side"] == "BEAR" else move < 0
        return {**view, "ok": True, "trend": False, "reversed": reversed_, "stale": True, "fallback": True,
                "move_pct": round(move, 3), "gap_pct": None, "proxy_close": close, "proxy_vwap": 0.0,
                "proxy_open": day_open,
                "reason": f"지수 {proxy} {move:+.2f}% · 시가 기준(현재가 대체, VWAP 미확인)"}

    def _regime_trend_exit(self, symbol, current_price, avg_price, view=None, market=None):
        """Exit of the trend hold: -stop_pct, or the index back across its VWAP."""
        market = market or self._regime_trend_market(symbol) or "KS"
        current_price = self._safe_float(current_price, 0)
        avg_price = self._safe_float(avg_price, 0)
        if current_price <= 0 or avg_price <= 0:
            return None
        stop_pct = self._regime_trend_params(market)["stop_pct"]
        if current_price <= avg_price * (1 - stop_pct / 100):
            return {"action": "SELL_STOP_LOSS", "reason": f"방향 추세 손절 (평단 -{stop_pct:g}%)", "risk_exit": True}
        view = view if view is not None else self._regime_trend_view(symbol, market=market)
        if view.get("ok") and view.get("reversed"):
            label = self._REGIME_OPEN_REASON if self._regime_trend_params(market).get("exit_mode") == "open" else self._REGIME_REVERSAL_REASON
            return {"action": "SELL_FULL", "reason": f"{label} — 방향 추세 종료 청산 ({view.get('reason', '')})", "risk_exit": True}
        return None

    def _regime_trend_entered_today(self, state, market="KS"):
        """One trend entry per ETF per session, as in the validated replay.

        10-22 LIVE: the user sold 252670 by hand at 109 (the position simply
        vanished from the balance, leaving no exit record), and two minutes
        later the still-valid signal bought 2,972 shares back at 110. Any
        buy filled this session counts, however the position ended."""
        if self._is_us_market(market):
            cutoff = self._now() - datetime.timedelta(hours=16)
            since = cutoff.strftime("%Y-%m-%d %H:%M:%S")
            same = lambda ts: str(ts or "")[:19] >= since
        else:
            today = self._now().strftime("%Y-%m-%d")
            same = lambda ts: str(ts or "")[:10] == today
        for order in state.get("orders", []) or []:
            if not str(order.get("action", "")).upper().startswith("BUY"):
                continue
            if str(order.get("status", "")).upper() in ("CANCELLED", "REJECTED", "ERROR", "FAILED"):
                continue
            if same(order.get("timestamp")) and self._safe_int(order.get("qty", 0), 0) > 0:
                return True
        return False

    def _regime_trend_cooling(self, state, minutes):
        if minutes <= 0 or not str(state.get("last_exit_action", "") or "").startswith("SELL"):
            return False
        try:
            last = datetime.datetime.strptime(str(state.get("last_exit_watch_at", ""))[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
        return (self._now() - last).total_seconds() < minutes * 60

    # 10-19: Yahoo's KS minute data stops at 15:00, so the 15:00~15:30 move
    # (late drops, the closing auction) could not be replayed. Keep KIS's own
    # 1-minute bars of the trend rule's indexes and ETFs for later studies.
    _KS_ARCHIVE_SYMBOLS = ("069500", "229200", "122630", "233740", "252670", "114800", "251340")
    _KS_ARCHIVE_AFTER_HHMM = 1540

    def _ks_minute_archive_path(self, day):
        return f"{self._data_root()}/ks_minute_archive/{day}.json"

    def archive_ks_minute_bars(self, max_symbols=3):
        """After the KS close on weekdays: save today's KIS 1-minute bars.

        Read-only quotation queries. The KIS call limiter is shared with LIVE
        and the US session (10-19 17:37: "호출 대기 한도 초과"), so each pass
        fetches at most `max_symbols` missing symbols, keeps what it got and
        the next pass fills the rest. Returns "done" once all are saved."""
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        if now.weekday() >= 5 or now.hour * 100 + now.minute < self._KS_ARCHIVE_AFTER_HHMM:
            return {"status": "waiting", "day": day}
        fs = self._fs()
        path = self._ks_minute_archive_path(day)
        payload = {"date": day, "source": "kis_inquire_time_itemchartprice", "bars": {}, "errors": {}}
        if fs.exists(path):
            payload = fs.read.json(path, default=None) or payload
        missing = [symbol for symbol in self._KS_ARCHIVE_SYMBOLS if symbol not in payload.get("bars", {})]
        if not missing:
            return {"status": "done", "day": day}
        # Market data, not an order: use the quotation API directly like the
        # live minute feed does (the day-trade broker is the order-policy wrapper).
        api = self.struct.kis_api
        errors, added = {}, []
        for symbol in missing[:max(1, int(max_symbols))]:
            try:
                with api.request_options(timeout=30, retries=1):
                    bars = api.get_domestic_minute_bars(symbol, since_hhmmss="090000")
                rows = [bar for bar in bars or [] if str(bar.get("date", "")) == day]
                if rows:
                    payload.setdefault("bars", {})[symbol] = rows
                    added.append(symbol)
                else:
                    errors[symbol] = "no bars"
            except Exception as exc:
                errors[symbol] = str(exc)[:200]
        payload["errors"] = errors
        if added:
            fs.makedirs(f"{self._data_root()}/ks_minute_archive")
            fs.write.json(path, payload)
        if errors and not added:
            # A holiday or a busy gateway: nothing new, retry next pass.
            self._append_runtime_log("warning", f"국장 분봉 보관 대기: {list(errors.items())[:2]}", dedup_sec=1800)
        left = [symbol for symbol in self._KS_ARCHIVE_SYMBOLS if symbol not in payload.get("bars", {})]
        if not left:
            self._append_runtime_log("info", f"국장 분봉 보관 완료 {day}: {len(payload['bars'])}종목", dedup_sec=3600)
            return {"status": "saved", "day": day, "symbols": sorted(payload["bars"]), "attempted": len(added) + len(errors)}
        return {"status": "partial" if payload.get("bars") else "empty", "day": day, "missing": left, "errors": errors,
                "attempted": len(added) + len(errors)}

    # 10-21: the trend rule's evidence was 60 days of Yahoo 5m bars; Yahoo's
    # hourly history disagreed (-13.8% vs +63.9% on the same days) because it
    # is too coarse. A year of KIS 1-minute bars (real account history) lets
    # the rule and day-type variants be re-validated. Read-only quotations.
    _BACKFILL_STATE = sys.__dict__.setdefault("_stock8_ks_backfill", {"running": False})

    def backfill_ks_minute_archive(self, days_back=370, symbols=None, sleep_between=0.0):
        """Fill ks_minute_archive/<date>.json for past weekdays; resumable."""
        state = self._BACKFILL_STATE
        if state.get("running"):
            return dict(state)
        state.clear()
        state.update(running=True, started_at=self._timestamp(), done_days=0, skipped_days=0, empty_days=0,
                     errors=0, last_day="", last_error="")
        symbols = list(symbols or self._KS_ARCHIVE_SYMBOLS)
        api = self.struct.kis_api
        fs = self._fs()
        try:
            fs.makedirs(f"{self._data_root()}/ks_minute_archive")
            today = self._now().date()
            for back in range(1, int(days_back) + 1):
                day = today - datetime.timedelta(days=back)
                if day.weekday() >= 5:
                    continue
                key = day.strftime("%Y-%m-%d")
                path = self._ks_minute_archive_path(key)
                payload = {"date": key, "source": "kis_inquire_time_dailychartprice", "bars": {}, "errors": {}}
                if fs.exists(path):
                    payload = fs.read.json(path, default=None) or payload
                missing = [sym for sym in symbols if sym not in payload.get("bars", {})]
                if not missing:
                    state["skipped_days"] += 1
                    continue
                got = 0
                for sym in missing:
                    try:
                        rows = api.get_domestic_minute_bars_for_day(sym, key)
                        if rows:
                            payload.setdefault("bars", {})[sym] = rows
                            got += 1
                    except Exception as exc:
                        state["errors"] += 1
                        state["last_error"] = f"{key} {sym}: {str(exc)[:120]}"
                    if sleep_between:
                        _clock.sleep(sleep_between)
                if got:
                    fs.write.json(path, payload)
                    state["done_days"] += 1
                else:
                    state["empty_days"] += 1  # holiday, or older than the API keeps
                state["last_day"] = key
                if state["empty_days"] >= 15 and state["done_days"] == 0 and back > 30:
                    break  # the account cannot reach history; stop early
        finally:
            state["running"] = False
            state["finished_at"] = self._timestamp()
        return dict(state)

    # 11-30: only the seven ETFs above had minute bars, so blocked candidates
    # (KH바텍, 지니언스, ...) could not be replayed the next day. After the KS
    # close, also keep today's discovery universe and leaderboard symbols.
    # Market data only, one file per day under ks_minute_archive/universe/.
    _KS_UNIVERSE_ARCHIVE_UNTIL_HHMM = 1700  # before US premarket (17:00 KST in DST)
    _KS_UNIVERSE_MAX_ATTEMPTS = 3
    _KS_UNIVERSE_TERMINAL = ("done", "saved", "off", "disabled", "holiday", "no_universe", "window_closed")
    _KS_UNIVERSE_STATE = sys.__dict__.setdefault("_stock8_ks_universe_archive", {})
    # KIS budget of one archive pass (ETF archive + universe archive) in
    # symbol queries. One full-day query walks back 30 bars per page from
    # 15:30, about 14 pages, so 3 symbols = about 42 KIS calls per pass.
    _KS_ARCHIVE_PASS_SYMBOL_BUDGET = 3
    # A saved day must cover the session: first bar by 09:05, last bar from
    # 15:19 (a later open, e.g. the CSAT day, stays "incomplete").
    _KS_SESSION_FIRST_BAR_LATEST = "09:05"
    _KS_SESSION_LAST_BAR_EARLIEST = "15:19"

    def _ks_universe_archive_dir(self):
        return f"{self._data_root()}/ks_minute_archive/universe"

    def _ks_universe_archive_path(self, day):
        return f"{self._ks_universe_archive_dir()}/{day}.json"

    def _ks_universe_archive_limits(self):
        days = max(1, min(3650, self._safe_int(self._config("daytrade_ks_universe_archive_days", "90"), 90)))
        max_mb = max(10.0, self._safe_float(self._config("daytrade_ks_universe_archive_max_mb", "400"), 400.0))
        max_symbols = max(1, min(100, self._safe_int(self._config("daytrade_ks_universe_archive_max_symbols", "40"), 40)))
        return days, max_mb * 1024 * 1024, max_symbols

    def _ks_universe_symbols(self, day, cap):
        """Today's KS universe: leaderboard symbols first, then discovery
        symbols, from today's recommendation history (every retraining) and
        the latest recommendation. Returns (symbols, latest generated_at)."""
        leaders, discovery, generated_at = [], [], ""
        try:
            directory = self.strategy._recommendation_history_dir("KS")
            path = os.path.join(self._fs().abspath(directory), f"{day}.jsonl")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    for raw in handle:
                        try:
                            row = json.loads(raw)
                        except ValueError:
                            continue
                        if row.get("kind") != "recommendation" or str(row.get("market", "")).upper() != "KS":
                            continue
                        leaders.extend(str((item or {}).get("symbol", "") or "") for item in row.get("leaderboard", []) or [])
                        discovery.extend(str(item or "") for item in row.get("discovery_symbols", []) or [])
                        generated_at = str(row.get("generated_at", "") or generated_at)
        except Exception:
            pass
        latest = self.strategy.latest_recommendation(allow_stale_day=False, market="KS") or {}
        if latest:
            leaders.extend(str((item or {}).get("symbol", "") or "") for item in latest.get("leaderboard", []) or [])
            discovery.extend(str(item or "") for item in latest.get("discovery_symbols", []) or [])
            generated_at = str(latest.get("generated_at", "") or generated_at)
        symbols = []
        for symbol in leaders + discovery:
            symbol = symbol.strip().upper()
            if len(symbol) == 6 and symbol.isalnum() and symbol not in symbols:
                symbols.append(symbol)
        return symbols[:cap], generated_at

    def _ks_session_coverage_issue(self, rows):
        """'' when the bars cover the regular session, else why not."""
        times = sorted(str((bar or {}).get("time", "") or "")[:5] for bar in rows)
        times = [value for value in times if len(value) == 5]
        if not times:
            return "incomplete: 시각 없음"
        if times[0] > self._KS_SESSION_FIRST_BAR_LATEST or times[-1] < self._KS_SESSION_LAST_BAR_EARLIEST:
            return f"incomplete: {times[0]}~{times[-1]} ({len(rows)}봉)"
        return ""

    def _read_json_file(self, rel_path):
        path = self._fs().abspath(rel_path)
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except ValueError:
            return None  # a damaged file is rebuilt by this pass

    def _write_json_atomic(self, rel_path, payload, retries=5, sleep=None):
        """Write to a temporary file, then os.replace() it over the target, so
        a reader never sees half a file. Windows can refuse the replace while
        another process has the file open; retry briefly."""
        sleep = sleep or _clock.sleep
        path = self._fs().abspath(rel_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            for attempt in range(max(1, int(retries))):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt >= max(1, int(retries)) - 1:
                        raise
                    sleep(0.1 * (attempt + 1))
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def archive_ks_universe_minute_bars(self, max_symbols=_KS_ARCHIVE_PASS_SYMBOL_BUDGET, min_interval_sec=2.0, sleep=None, clock=None):
        """One pass of the universe archive. PAPER only.

        KIS budget: at most `max_symbols` symbol queries per pass (the PAPER
        worker passes what the ETF archive left of _KS_ARCHIVE_PASS_SYMBOL_BUDGET,
        about 14 calls per symbol). Within one symbol the pages go at the
        PAPER gateway's own pace (one call per >= 1.1 s, shared across
        processes); before the next symbol the pass waits until
        `min_interval_sec` per page has passed, so on average the archive
        takes at most one call per 2 s and leaves the gateway at least half
        free for exits and other workers.

        OFF (daytrade auto OFF, feature OFF, hard lock or the archive switch)
        does nothing at all. Re-running the same day skips saved symbols. A
        failed or truncated symbol (session not covered, see
        _ks_session_coverage_issue) is recorded under `failures` (never saved
        as complete bars; truncated rows go to `partial_bars`) and retried on
        later passes up to _KS_UNIVERSE_MAX_ATTEMPTS.

        LIVE never runs this: its KIS limit is shared with real orders. The
        LIVE and PAPER discovery universes come from the same KIS rankings
        but are not guaranteed to be identical (11-30 they were)."""
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        if not _PAPER_MODE:
            return {"status": "disabled", "day": day, "reason": "PAPER 전용"}
        if not self.auto_enabled(market="KS"):
            return {"status": "off", "day": day}
        if str(self._config("daytrade_ks_universe_archive_enabled", "true") or "true").strip().lower() not in ("1", "true", "yes", "on"):
            return {"status": "disabled", "day": day}
        if now.weekday() >= 5 or self._ks_holiday(now):
            return {"status": "holiday", "day": day}
        hhmm = now.hour * 100 + now.minute
        if hhmm < self._KS_ARCHIVE_AFTER_HHMM:
            return {"status": "waiting", "day": day}
        if hhmm >= self._KS_UNIVERSE_ARCHIVE_UNTIL_HHMM:
            return {"status": "window_closed", "day": day}
        budget = max(0, min(int(max_symbols), self._KS_ARCHIVE_PASS_SYMBOL_BUDGET))
        if budget <= 0:
            return {"status": "deferred", "day": day, "reason": "이번 회차 KIS 예산을 ETF 보관이 사용"}
        days, max_bytes, cap = self._ks_universe_archive_limits()
        symbols, generated_at = self._ks_universe_symbols(day, cap)
        if not symbols:
            return {"status": "no_universe", "day": day}
        fs = self._fs()
        path = self._ks_universe_archive_path(day)
        payload = {"date": day, "source": "kis_inquire_time_itemchartprice", "scope": "universe",
                   "bars": {}, "partial_bars": {}, "errors": {}, "failures": {}, "universe": {}}
        loaded = self._read_json_file(path)
        if isinstance(loaded, dict):
            payload.update(loaded)
        for key in ("bars", "partial_bars", "errors", "failures", "universe"):
            if not isinstance(payload.get(key), dict):
                payload[key] = {}
        etf_saved = set()
        etf_path = self._ks_minute_archive_path(day)
        if fs.exists(etf_path):
            etf_saved = set(((fs.read.json(etf_path, default=None) or {}).get("bars") or {}).keys())
        bars, partial, failures, errors = payload["bars"], payload["partial_bars"], payload["failures"], payload["errors"]
        todo = [symbol for symbol in symbols if symbol not in bars and symbol not in etf_saved
                and not (failures.get(symbol) or {}).get("final")]
        payload["universe"] = {
            "symbols": symbols,
            "recommendation_generated_at": generated_at,
            "in_etf_archive": sorted(etf_saved & set(symbols)),
        }
        if not todo:
            self._prune_ks_universe_archive(day, days, max_bytes)
            return {"status": "done", "day": day, "saved": len(bars), "failed": sorted(failures)}
        api = self.struct.kis_api
        sleep = sleep or _clock.sleep
        clock = clock or _clock.monotonic
        pace = self._KS_UNIVERSE_STATE.setdefault(self._data_root(), {"next_call_at": 0.0})
        added, failed = [], []
        for symbol in todo[:budget]:
            wait = float(pace.get("next_call_at", 0.0) or 0.0) - clock()
            if wait > 0:
                sleep(wait)
            started = clock()
            rows, error = [], ""
            try:
                with api.request_options(timeout=60, retries=1):
                    fetched = api.get_domestic_minute_bars(symbol, since_hhmmss="090000", max_pages=16)
                rows = [bar for bar in fetched or [] if str((bar or {}).get("date", "")) == day
                        and self._safe_float((bar or {}).get("close", 0), 0) > 0]
                error = "no bars" if not rows else self._ks_session_coverage_issue(rows)
            except Exception as exc:
                error = str(exc)[:200] or type(exc).__name__
            # About 30 bars per page; wait min_interval_sec per page in all.
            pages = max(1, math.ceil(len(rows) / 30.0))
            pace["next_call_at"] = started + pages * max(0.0, float(min_interval_sec))
            if rows and not error:
                bars[symbol] = rows
                for store in (partial, failures, errors):
                    store.pop(symbol, None)
                added.append(symbol)
                continue
            if rows:
                partial[symbol] = rows  # kept for reference, never as a complete day
            attempts = self._safe_int((failures.get(symbol) or {}).get("attempts", 0), 0) + 1
            failures[symbol] = {"error": error, "attempts": attempts, "last_at": self._timestamp(),
                                "incomplete": error.startswith("incomplete"),
                                "final": attempts >= self._KS_UNIVERSE_MAX_ATTEMPTS}
            errors[symbol] = error
            failed.append(symbol)
        payload["updated_at"] = self._timestamp()
        self._write_json_atomic(path, payload, sleep=sleep)
        left = [symbol for symbol in symbols if symbol not in bars and symbol not in etf_saved
                and not (failures.get(symbol) or {}).get("final")]
        if not left:
            final_failed = sorted(symbol for symbol in failures if (failures.get(symbol) or {}).get("final"))
            self._append_runtime_log("info", f"국장 유니버스 분봉 보관 완료 {day}: 저장 {len(bars)}종목 · 실패 {len(final_failed)}종목",
                                     meta={"failed": final_failed[:20]}, dedup_sec=3600)
            self._prune_ks_universe_archive(day, days, max_bytes)
            return {"status": "saved", "day": day, "saved": len(bars), "added": added, "failed": final_failed}
        return {"status": "partial", "day": day, "added": added, "failed": failed, "remaining": left}

    def _prune_ks_universe_archive(self, day, days, max_bytes):
        """Once a day: drop universe files older than `days`, then the oldest
        until the folder is under `max_bytes`. Today's file is kept. The ETF
        archive next to it is never touched. The day is marked only after a
        prune that succeeded, so a failure is retried on the next pass."""
        marker = self._KS_UNIVERSE_STATE.setdefault(f"pruned:{self._data_root()}", {"day": ""})
        if marker.get("day") == day:
            return
        try:
            root = self._fs().abspath(self._ks_universe_archive_dir())
            if os.path.isdir(root):
                cutoff = (datetime.datetime.strptime(day, "%Y-%m-%d") - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
                files = sorted(name for name in os.listdir(root) if name.endswith(".json") and len(name) == 15)
                kept = []
                for name in files:
                    if name[:10] < cutoff:
                        os.remove(os.path.join(root, name))
                    else:
                        kept.append(name)
                total = sum(os.path.getsize(os.path.join(root, name)) for name in kept)
                for name in kept:
                    if total <= max_bytes or name[:10] >= day:
                        break
                    size = os.path.getsize(os.path.join(root, name))
                    os.remove(os.path.join(root, name))
                    total -= size
            marker["day"] = day
        except Exception as exc:
            self._append_runtime_log("warning", f"국장 유니버스 분봉 정리 실패: {str(exc)[:160]}", dedup_sec=3600)

    def _regime_trend_reversed_today(self, state, market="KS"):
        """10-19: KOSDAQ150 gapped +2% and then ranged around its VWAP, so the
        rule bought every pop above VWAP and sold every dip (PAPER 1 win / 5
        losses, -₩1.0M by 11:00). Over 60 days of 5m bars, no re-entry after
        an index VWAP exit lifted the replay from +16.2% to +32.3% (0.10% RT
        cost; both halves up: +21.7% / +10.6%; worst day -13.6% -> -7.5%)."""
        today = self._now().strftime("%Y-%m-%d")
        # An operator reset (10-20: exits caused by the old live-price check,
        # see _regime_signal_bar_minutes) forgives reversal exits before it.
        reset_at = str(self._config("daytrade_regime_trend_reversal_reset_at", "") or "")[:19]
        reset_at = reset_at if reset_at[:10] == today else ""

        def counts(stamp):
            stamp = str(stamp or "")[:19]
            return stamp[:10] == today and stamp > reset_at

        if counts(state.get("regime_reversal_exit_at", "")):
            return True
        # A sell confirmed later by the pending-order sync records its own
        # reason, so also read the reason the sell order was placed with.
        return any(
            counts((order or {}).get("timestamp", ""))
            and str((order or {}).get("action", "") or "").upper().startswith("SELL")
            and str((order or {}).get("reason", "") or "").startswith(self._REGIME_TREND_END_REASONS)
            for order in list(state.get("orders", []) or [])
        )

    def _regime_trend_stopped(self, state, hours):
        """10-16: 122630 stopped at 10:28, re-entered at 11:33 and stopped again
        at 12:41 (-₩1.04M). Over 09-16..10-16 a same-session block after a stop
        lifted the replay from +17.1% to +21.3% (80 -> 75 trades)."""
        if hours <= 0 or "STOP" not in str(state.get("last_exit_action", "") or "").upper():
            return False
        return self._regime_trend_cooling(state, hours * 60)

    def _regime_trend_signal(self, symbol, market, seed, name, strategy_id, sync_broker, allow_buy):
        """PAPER: hold a direction ETF while the index trends its way.

        KS, 10-15 (KOSPI -8%): the inverse ETFs traded above VWAP 97-98% of
        the day, but the scalping rules' guards blocked all 111 breakout
        signals. Over 09-16..10-15 this rule (fixed before testing: 1.0% move,
        VWAP reversal, -1.5% stop, flat at the close) made +15.5% over 76
        trades, +5.3% without 10-15. US, 09-17..10-14, the same rule on
        SQQQ/PSQ/SH/SPXU/SOXS/QLD/SSO/USD: +6.0% over 30 trades (mostly SOXS).
        """
        symbol = str(symbol).strip().upper()
        market = "US" if self._is_us_market(market) else "KS"
        if not self._regime_trend_enabled(market) or symbol not in self._regime_trend_pairs(market):
            raise ValueError("시장 방향 추세 전략이 꺼져 있거나 방향성 ETF가 아닙니다.")
        if sync_broker:
            self._sync_broker_positions()
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        us = market == "US"  # a US sync stores itself; the pass ends in _store_signal_state
        if state.get("pending_buy_order_no"):
            self._sync_pending_buy(state, symbol, market)
            if not us:
                self._store_state(state)
        if state.get("pending_sell_order_no"):
            # 10-19 LIVE: a 122630 market sell was not confirmed at submit time
            # and the broker sync then zeroed the position. The exit watch only
            # reconciles held slots, so the pending sell blocked the ETF for
            # the rest of the day. Reconcile it here as well.
            self._sync_pending_sell(state, symbol, market)
            if not us:
                self._store_state(state)
        us_marks = self._us_order_marks(state) if us else None
        session, bar = self._latest_snapshot(symbol, market=market)
        bar = bar or {}
        price = self._safe_float(bar.get("close", 0), 0)
        params = self._regime_trend_params(market)
        view = self._regime_trend_view(symbol, market=market)
        qty = self._safe_int(state.get("position_qty", 0), 0)
        avg_price = self._safe_float(state.get("avg_price", 0), 0)
        now_hm = self._regime_trend_clock(market)[1]
        gap_up = (params.get("skip_gap_up_pct", 0) > 0 and view.get("gap_pct") is not None
                  and view["gap_pct"] >= params["skip_gap_up_pct"])
        gap_up_bull = params.get("gap_up_bull_start", "")
        entry_start = gap_up_bull if gap_up and gap_up_bull else params["start"]
        # The order path refuses a buy without a live price source; carry the
        # snapshot's (KIS quote) one, which also blocks buys on stale bars.
        signal = {"action": "HOLD", "order_qty": 0, "strategy_id": strategy_id, "current_price": price,
                  "price_source": str(bar.get("price_source", "") or ""),
                  "reason": view.get("reason", "시장 방향 대기"), "regime_view": view}
        if state.get("pending_buy_order_no") or state.get("pending_sell_order_no"):
            signal["reason"] = "미체결 주문 확인 중: 중복 주문 금지"
        elif qty > 0:
            exit_signal = self._regime_trend_exit(symbol, price, avg_price, view=view, market=market)
            if exit_signal is None and self._is_market_close_approaching(market):
                exit_signal = {"action": "SELL_FULL", "reason": "방향 추세 장마감 평탄화 (오버나잇 미보유)", "risk_exit": True}
            if exit_signal:
                signal.update(action=exit_signal["action"], order_qty=qty, reason=exit_signal["reason"],
                              risk_exit=exit_signal["risk_exit"])
            else:
                signal["reason"] = f"방향 추세 보유 중 · {view.get('reason', '')}"
        elif not allow_buy:
            signal["reason"] = "신규 진입 비활성"
        elif self._regime_trend_pairs(market)[symbol][0] not in self._regime_trend_sides(market):
            signal["reason"] = "이 시장은 방향 추세 " + ("롱" if "BULL" in self._regime_trend_sides(market) else "인버스") + " ETF만 진입합니다"
        elif not view.get("ok"):
            pass
        elif view.get("stale"):
            signal["reason"] = f"지수 {view.get('proxy', '')} 실시간 분봉 지연(대체 데이터) — 신규 진입 보류"
        elif gap_up and not (gap_up_bull and self._regime_trend_pairs(market)[symbol][0] == "BULL"):
            signal["reason"] = (f"갭상승일(지수 {view.get('proxy', '')} 시가 {view['gap_pct']:+.2f}%) — "
                                + ("인버스 신규 진입 쉬기" if gap_up_bull else "오늘은 신규 진입 쉬기"))
        elif not (entry_start <= now_hm <= params["end"]):
            signal["reason"] = f"방향 추세 진입 시간 외 ({entry_start}~{params['end']}{' ET' if market == 'US' else ''})"
        elif self._regime_trend_stopped(state, params["stop_block_hours"]):
            signal["reason"] = "오늘 손절한 종목 · 같은 장중 재진입 차단"
        elif params["reversal_block"] and self._regime_trend_reversed_today(state, market):
            signal["reason"] = "오늘 지수 VWAP 이탈로 청산한 종목 · 횡보장 재진입 차단"
        elif self._regime_trend_entered_today(state, market):
            signal["reason"] = "오늘 이미 진입했던 종목 — 같은 날 재진입 안 함 (직접 매도 포함)"
        elif self._regime_trend_cooling(state, params["cooldown_min"]):
            signal["reason"] = f"청산 후 {params['cooldown_min']}분 재진입 대기"
        elif not view.get("trend"):
            signal["reason"] = f"시장 방향 대기 · {view.get('reason', '')} (기준 ±{params['move_pct']:g}%)"
        elif params.get("max_move_pct", 0) > 0 and abs(self._safe_float(view.get("move_pct", 0), 0)) > params["max_move_pct"]:
            signal["reason"] = (f"지수가 시가 대비 이미 {abs(self._safe_float(view.get('move_pct', 0), 0)):.2f}% 움직임 — "
                                f"늦은 추격 진입 안 함 (상한 {params['max_move_pct']:g}%)")
        elif price <= 0 or price <= self._safe_float(bar.get("vwap", 0), 0):
            signal["reason"] = f"ETF가 VWAP 아래 — 추세 확인 대기 · {view.get('reason', '')}"
        else:
            budget = seed
            if market == "US":
                budget = self._safe_float(self._market_buy_budget(seed, price, market="US").get("buy_budget", 0), 0)
            order_qty = self._buy_qty(budget, price)
            if order_qty > 0:
                signal.update(action="BUY1", order_qty=order_qty,
                              reason=f"{'하락' if view['side'] == 'BEAR' else '상승'} 추세 진입 · {view.get('reason', '')}")
            else:
                signal["reason"] = "배정 시드로 1주도 살 수 없음"
        state["last_signal_reason"] = signal["reason"]
        if price > 0:
            state["last_price"] = price
        return dict(state=state, signal=signal, profile=self._profile_for(symbol, strategy_id, market),
                    bar=bar, session=session or {}, feature_snapshot={"regime_view": view}, us_order_marks=us_marks)

    def _with_regime_trend_candidates(self, rows, payload, market="KS"):
        """PAPER: every pass, evaluate the direction ETFs with the trend rule
        first. Their scalping candidates are dropped unless they hold a
        position (those still need their own exits)."""
        if not self._regime_trend_enabled(market):
            return rows
        market = "US" if self._is_us_market(market) else "KS"
        etfs = self._regime_trend_pairs(market)
        kept = [row for row in rows if str(row.get("symbol", "")).upper() not in etfs or row.get("source") == "active_position"]
        held = {str(row.get("symbol", "")).upper() for row in kept if row.get("source") == "active_position"}
        total = self._safe_float(payload.get("total_seed_krw", payload.get("effective_seed", 0)), 0)
        remaining = self._safe_float(payload.get("remaining_seed_krw", total), total)
        added = []
        sides = self._regime_trend_sides(market)
        for symbol in etfs:
            if symbol in held or not self.analysis_allowed(symbol):
                continue
            if etfs[symbol][0] not in sides:
                continue
            added.append({
                "symbol": symbol, "market": market, "name": self.strategy.symbol_name(symbol) if market == "KS" else symbol,
                "strategy_id": self._REGIME_TREND_STRATEGY, "source": "regime_trend", "score": 0,
                "entry_seed_krw": self._risk_sized_entry_seed_krw(symbol, self._REGIME_TREND_STRATEGY, market, total, remaining),
                "last_price": 0,
            })
        return added + kept

    _MOMENTUM_STRATEGY = "paper_momentum_ride"

    def _momentum_enabled(self, market="KS"):
        if not _PAPER_MODE:
            return False
        key = "daytrade_paper_us_momentum_enabled" if self._is_us_market(market) else "daytrade_paper_momentum_enabled"
        return str(self._config(key, "true") or "true").strip().lower() in ("1", "true", "yes", "on")

    def _momentum_params(self, market="KS"):
        us = self._is_us_market(market)
        prefix = "daytrade_momentum_us_" if us else "daytrade_momentum_"

        def number(key, default):
            return self._safe_float(self._config(prefix + key, str(default)), default)
        return {
            "in_play_pct": number("in_play_pct", 5.0),
            # KS stops short of the +30% limit, where a locked book cannot exit.
            "max_change_pct": number("max_change_pct", 45.0 if us else 25.0),
            "min_volume": number("min_volume", 1_000_000 if us else 0),
            "min_turnover": number("min_turnover", 10_000_000 if us else 3_000_000_000),
            "volume_ratio": number("volume_ratio", 1.5),
            "trail_pct": number("trail_pct", 3.0),
            "stop_pct": number("stop_pct", 4.0),
            "start": str(self._config(prefix + "start", "10:00" if us else "09:30") or ("10:00" if us else "09:30")),
            "end": self._session_entry_end(prefix, us),
            "cooldown_min": max(0, self._safe_int(self._config(prefix + "cooldown_min", "15"), 15)),
            "max_entries": max(1, self._safe_int(self._config(prefix + "max_entries", "3"), 3)),
            "candidates": max(1, min(20, self._safe_int(self._config(prefix + "candidates", "10"), 10))),
        }

    def _momentum_frame(self, symbol, market):
        """Today's closed bars, the newest closed bar and the day's totals.
        The last bar of a live session is still forming, so it is dropped."""
        session, bar = self._latest_snapshot(symbol, market=market)
        bar = bar or {}
        bars = list((session or {}).get("bars", []) or [])
        if not bars or str((session or {}).get("date", ""))[:10] != self._regime_trend_clock(market)[0]:
            return None
        closed = bars[:-1] if len(bars) > 1 else bars
        prev_close = self._safe_float(bar.get("quote_prev_close", 0), 0) or self._safe_float((session or {}).get("prev_close", 0), 0)
        return {
            "session": session, "bar": bar, "closed": closed, "signal_bar": closed[-1],
            "price": self._safe_float(bar.get("close", 0), 0), "price_source": str(bar.get("price_source", "") or ""),
            "prev_close": prev_close,
            "day_volume": sum(self._safe_float(row.get("volume", 0), 0) for row in bars),
            "day_turnover": sum(self._safe_float(row.get("close", 0), 0) * self._safe_float(row.get("volume", 0), 0) for row in bars),
        }

    def _momentum_exit(self, state, frame, avg_price, market):
        """Trail 3% under the highest close since entry, VWAP break, -4% stop."""
        params = self._momentum_params(market)
        avg_price = self._safe_float(avg_price, 0)
        if not frame or avg_price <= 0:
            return None
        price = frame["price"] or self._safe_float(frame["signal_bar"].get("close", 0), 0)
        if price > 0 and price <= avg_price * (1 - params["stop_pct"] / 100):
            return {"action": "SELL_STOP_LOSS", "reason": f"급등주 편승 손절 (평단 -{params['stop_pct']:g}%)", "risk_exit": True}
        recent = [self._safe_float(row.get("close", 0), 0) for row in frame["closed"][-5:]]
        peak = max([self._safe_float(state.get("momentum_peak", 0), 0), avg_price] + recent)
        state["momentum_peak"] = round(peak, 4)
        close = self._safe_float(frame["signal_bar"].get("close", 0), 0)
        vwap = self._safe_float(frame["signal_bar"].get("vwap", 0), 0)
        if close > 0 and close <= peak * (1 - params["trail_pct"] / 100):
            return {"action": "SELL_FULL", "reason": f"급등주 고점 대비 -{params['trail_pct']:g}% 추적 청산 (고점 {peak:,.2f})", "risk_exit": True}
        if close > 0 and vwap > 0 and close < vwap:
            return {"action": "SELL_FULL", "reason": "급등주 VWAP 이탈 청산", "risk_exit": True}
        return None

    def _momentum_entries_today(self, state):
        today = self._now().strftime("%Y-%m-%d")
        return sum(1 for order in list(state.get("orders", []) or [])
                   if str(order.get("action", "")).startswith("BUY") and order.get("strategy_id") == self._MOMENTUM_STRATEGY
                   and str(order.get("timestamp", "")).startswith(today))

    def _momentum_signal(self, symbol, market, seed, name, strategy_id, sync_broker, allow_buy):
        """PAPER: ride today's movers (US and KS).

        Rule fixed before testing (breakout continuation): in play at +5% on
        the previous close with volume, entry when a closed bar sets a new
        20-bar high above VWAP on 1.5x volume, exit on a 3% trail from the
        peak close, a VWAP break, -4% or the close. US replay 09-16..10-14
        (141 theme names, weak tape): 333 trades, -55% summed, PF 0.76. It
        runs at the user's request to collect forward evidence; its results
        are kept apart by strategy id.
        """
        symbol = str(symbol).strip().upper()
        market = "US" if self._is_us_market(market) else "KS"
        if not _PAPER_MODE:
            raise ValueError("급등주 편승 전략은 모의투자 전용입니다.")
        if sync_broker:
            self._sync_broker_positions()
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        if state.get("pending_buy_order_no"):
            self._sync_pending_buy(state, symbol, market)
            if market != "US":  # a US sync stores itself; the pass ends in _store_signal_state
                self._store_state(state)
        us_marks = self._us_order_marks(state) if market == "US" else None
        params = self._momentum_params(market)
        frame = self._momentum_frame(symbol, market)
        bar = (frame or {}).get("bar", {}) or {}
        price = (frame or {}).get("price", 0) or 0
        qty = self._safe_int(state.get("position_qty", 0), 0)
        avg_price = self._safe_float(state.get("avg_price", 0), 0)
        signal = {"action": "HOLD", "order_qty": 0, "strategy_id": strategy_id, "current_price": price,
                  "price_source": (frame or {}).get("price_source", ""), "reason": "급등 조건 대기"}
        if state.get("pending_buy_order_no") or state.get("pending_sell_order_no"):
            signal["reason"] = "미체결 주문 확인 중: 중복 주문 금지"
        elif qty > 0:
            exit_signal = self._momentum_exit(state, frame, avg_price, market)
            if exit_signal is None and self._is_market_close_approaching(market):
                exit_signal = {"action": "SELL_FULL", "reason": "급등주 편승 장마감 정리 (오버나잇 미보유)", "risk_exit": True}
            if exit_signal:
                signal.update(action=exit_signal["action"], order_qty=qty, reason=exit_signal["reason"],
                              risk_exit=exit_signal["risk_exit"])
            else:
                signal["reason"] = f"급등주 편승 보유 중 (고점 {self._safe_float(state.get('momentum_peak', 0), 0):,.2f})"
        else:
            state["momentum_peak"] = 0
            now_hm = self._regime_trend_clock(market)[1]
            if not allow_buy:
                signal["reason"] = "신규 진입 비활성"
            elif frame is None:
                signal["reason"] = "오늘 분봉 미수신"
            elif not (params["start"] <= now_hm <= params["end"]):
                signal["reason"] = f"급등주 진입 시간 외 ({params['start']}~{params['end']}{' ET' if market == 'US' else ''})"
            elif self._regime_trend_cooling(state, params["cooldown_min"]):
                signal["reason"] = f"청산 후 {params['cooldown_min']}분 재진입 대기"
            elif self._momentum_entries_today(state) >= params["max_entries"]:
                signal["reason"] = f"종목당 하루 {params['max_entries']}회 진입 한도"
            else:
                change = (price / frame["prev_close"] - 1) * 100 if frame["prev_close"] > 0 and price > 0 else 0.0
                closed = frame["closed"]
                signal_bar = frame["signal_bar"]
                prior = closed[-21:-1]
                close = self._safe_float(signal_bar.get("close", 0), 0)
                vwap = self._safe_float(signal_bar.get("vwap", 0), 0)
                prior_high = max([self._safe_float(row.get("high", 0), 0) for row in prior] or [0])
                prior_volume = [self._safe_float(row.get("volume", 0), 0) for row in prior]
                volume_mean = sum(prior_volume) / len(prior_volume) if prior_volume else 0.0
                if not (params["in_play_pct"] <= change <= params["max_change_pct"]):
                    signal["reason"] = f"급등 조건 미달 (전일 대비 {change:+.2f}%, 기준 +{params['in_play_pct']:g}~{params['max_change_pct']:g}%)"
                elif frame["day_volume"] < params["min_volume"] or frame["day_turnover"] < params["min_turnover"]:
                    signal["reason"] = "급등주 거래량/거래대금 부족"
                elif len(prior) < 20 or volume_mean <= 0:
                    signal["reason"] = "분봉 20개 이상 필요"
                elif not (close > vwap > 0 and close > prior_high and self._safe_float(signal_bar.get("volume", 0), 0) >= volume_mean * params["volume_ratio"]):
                    signal["reason"] = f"급등주 돌파 대기 (전일 대비 {change:+.2f}%)"
                else:
                    budget = seed
                    if market == "US":
                        budget = self._safe_float(self._market_buy_budget(seed, price, market="US").get("buy_budget", 0), 0)
                    order_qty = self._buy_qty(budget, price)
                    if order_qty > 0:
                        signal.update(action="BUY1", order_qty=order_qty,
                                      reason=f"급등주 편승 진입 · 전일 대비 {change:+.2f}% · 20분 고점·거래량 돌파")
                    else:
                        signal["reason"] = "배정 시드로 1주도 살 수 없음"
        state["last_signal_reason"] = signal["reason"]
        if price > 0:
            state["last_price"] = price
        return dict(state=state, signal=signal, profile=self._profile_for(symbol, strategy_id, market),
                    bar=bar, session=(frame or {}).get("session", {}) or {}, feature_snapshot={},
                    us_order_marks=us_marks)

    _RULE_STRATEGIES = {
        "KS": {"vrev", "volume_breakout"},
        "US": {"us_premarket", "us_breakout", "us_pullback", "us_vwap", "us_opening_reclaim"},
    }

    def _rule_strategies_paused(self, market="KS"):
        """True when every backtested rule strategy of the market is paused."""
        raw = str(self._config("daytrade_paused_entry_strategies", "") or "")
        paused = {item.strip().lower() for item in raw.split(",") if item.strip()}
        rules = self._RULE_STRATEGIES["US" if self._is_us_market(market) else "KS"]
        return bool(paused) and rules <= paused

    @staticmethod
    def _mask_cash_error(text):
        """Exception text reaches the runtime log, the cycle message and
        /report: hide local paths (an OSError on the gateway lock file names
        C:\\Users\\<name>\\...) and any 8+ digit run (account numbers)."""
        import re as _re
        text = _re.sub(r"[A-Za-z]:[\\/][^\s'\"]*", "<경로>", str(text or ""))
        return _re.sub(r"\d{8,}", "****", text)

    def _entry_gate_scope(self, market="KS"):
        """What the recommendation gate's "단타 신규 진입 차단 (...)" covers.

        The gate empties only the recommended scalping candidates; the auto
        cycle adds the direction trend ETFs afterwards on their own rule
        (_with_regime_trend_candidates). 12-02: the daily report showed "국내
        단타 막힘" on a day with direction trend fills. Text only. Where the
        trend rule does not run (off, or US entries off) just the market."""
        market = "US" if self._is_us_market(market) else "KS"
        try:
            trend = self._regime_trend_enabled(market)
            if trend and market == "US":
                trend = str(self._config("daytrade_us_entries_enabled", "true") or "true").strip().lower() != "false"
        except Exception:
            trend = False
        return f"{market} 일반 추천 · 방향 추세는 별도" if trend else market

    def _cash_read_block(self, candidate_payload, market="KS"):
        """Stop message when the budget is 0 because the KIS cash reads failed
        (not because the account has no cash), else "". 12-01 PAPER: every
        KIS call failed from 22:24 the night before and the cycle quietly
        said "no free seed"; this names the failure in the runtime log with
        the same "단타 신규 진입 차단" prefix the daily report reads."""
        payload = candidate_payload if isinstance(candidate_payload, dict) else {}
        if payload.get("cash_ok", True) is not False:
            return ""
        detail = str(payload.get("cash_error", "") or "").strip()[:160]
        message = "잔고 조회 실패로 신규 진입 중단" + (f" ({detail})" if detail else "")
        try:
            self._append_runtime_log("warning", f"단타 신규 진입 차단 ({market}): {message}",
                                     market=market, dedup_sec=300)
        except Exception:
            pass
        return f"증권사 잔고를 읽지 못해 신규 진입을 멈췄습니다. {message}"

    def _without_paused_entries(self, rows, market="KS"):
        """Drop new-entry candidates of strategies paused by
        daytrade_paused_entry_strategies (comma separated ids). Held positions
        keep their exits. 10-16: the user paused the rule strategies that
        showed no edge (KS vrev/volume_breakout, the US rule set).

        daytrade_us_entries_enabled=false stops every new US entry while the
        lane keeps running for the exits (turning daytrade_us_auto_enabled off
        would also stop the exit watch). 10-23: US intraday rules lost over 3
        years of data; the user turned PAPER US entries off."""
        if self._is_us_market(market) and str(self._config("daytrade_us_entries_enabled", "true") or "true").strip().lower() == "false":
            return [row for row in rows if row.get("source") == "active_position"]
        raw = str(self._config("daytrade_paused_entry_strategies", "") or "")
        paused = {item.strip().lower() for item in raw.split(",") if item.strip()}
        if not paused:
            return rows
        return [row for row in rows
                if row.get("source") == "active_position" or str(row.get("strategy_id", "") or "").strip().lower() not in paused]

    def _with_momentum_candidates(self, rows, payload, market="KS"):
        """PAPER: today's movers from the scan, evaluated with the momentum rule
        right after the direction ETFs. Symbols already in the list keep their
        own strategy (one state per symbol)."""
        if not self._momentum_enabled(market):
            return rows
        market = "US" if self._is_us_market(market) else "KS"
        params = self._momentum_params(market)
        try:
            if market == "US":
                self.strategy.refresh_us_dynamic_candidate_universe()
                universe = [row for row in (self.strategy.us_candidate_universe() or [])
                            if row.get("source") in ("yahoo_gainers", "kis_momentum_rank")]
            else:
                universe = list(self.strategy.candidate_universe("KS") or [])
        except Exception:
            universe = []
        present = {str(row.get("symbol", "")).upper() for row in rows}
        skip = set(self._regime_trend_pairs(market)) | present
        movers = []
        for row in universe:
            symbol = str(row.get("symbol", "") or "").strip().upper()
            if not symbol or symbol in skip or self._is_infinite_buy_symbol(symbol, market) or not self.analysis_allowed(symbol):
                continue
            if self._safe_float(row.get("change_pct", 0), 0) < params["in_play_pct"]:
                continue
            skip.add(symbol)
            movers.append(row)
        turnover_key = "turnover_usd" if market == "US" else "turnover_krw"
        movers.sort(key=lambda row: self._safe_float(row.get(turnover_key, 0), 0), reverse=True)
        total = self._safe_float(payload.get("total_seed_krw", payload.get("effective_seed", 0)), 0)
        remaining = self._safe_float(payload.get("remaining_seed_krw", total), total)
        added = [{
            "symbol": str(row["symbol"]).upper(), "market": market, "name": row.get("name", row["symbol"]),
            "strategy_id": self._MOMENTUM_STRATEGY, "source": "momentum", "score": 0,
            "entry_seed_krw": self._risk_sized_entry_seed_krw(str(row["symbol"]).upper(), self._MOMENTUM_STRATEGY, market, total, remaining),
            "last_price": self._safe_float(row.get("price", 0), 0),
        } for row in movers[:params["candidates"]]]
        if not added:
            return rows
        lead = [row for row in rows if row.get("source") == "regime_trend"]
        rest = [row for row in rows if row.get("source") != "regime_trend"]
        return lead + added + rest

    def _volume_breakout_exit(self, current_price, avg_price, profile, bar):
        """Exit rule of volume_breakout: target reached, or the breakout failed
        (price back under VWAP or the 20-bar low). A failed breakout is a risk
        exit, so the fee guard must not convert it into HOLD."""
        current_price = self._safe_float(current_price, 0)
        avg_price = self._safe_float(avg_price, 0)
        if current_price <= 0 or avg_price <= 0:
            return None
        profile = profile or {}
        take_profit_pct = self._safe_float(profile.get("breakout_take_profit_pct", 1.4), 1.4)
        if current_price >= avg_price * (1 + take_profit_pct / 100):
            return {"action": "SELL_FULL", "reason": f"거래량 돌파 목표 +{take_profit_pct:g}% 달성 청산", "risk_exit": False}
        bar = bar or {}
        low_20 = self._safe_float(bar.get("breakout_low_20", 0), 0)
        vwap = self._safe_float(bar.get("vwap", 0), 0)
        if (low_20 > 0 and current_price < low_20) or (vwap > 0 and current_price < vwap):
            return {"action": "SELL_FULL", "reason": "거래량 돌파 실패 — VWAP/20봉 저점 이탈 청산", "risk_exit": True}
        return None

    def _overnight_carry_policy(self, state, profile, bar, current_price=0, avg_price=0, market="KS"):
        profile = profile or {}
        if self._is_us_market(market):
            return {"enabled": False, "eligible": False, "reason": "미장 오버나잇 판정 미사용"}
        enabled = bool(profile.get("carry_overnight_enabled", True))
        if enabled is False:
            return {"enabled": False, "eligible": False, "reason": "오버나잇 비활성화 프로필"}
        pnl_pct = ((current_price / avg_price) - 1) * 100 if current_price > 0 and avg_price > 0 else 0.0
        vwap = self._safe_float(bar.get("vwap", 0), 0)
        min_vwap_ratio = self._safe_float(profile.get("carry_min_vwap_ratio", 0.997), 0.997)
        max_loss_pct = abs(self._safe_float(profile.get("carry_max_loss_pct", 0.8), 0.8))
        min_close_strength_pct = self._safe_float(profile.get("carry_min_close_strength_pct", -1.2), -1.2)
        if avg_price <= 0 or current_price <= 0:
            return {"enabled": enabled, "eligible": False, "reason": "평단가/현재가 부족"}
        if pnl_pct <= (-1.0 * max_loss_pct):
            return {"enabled": enabled, "eligible": False, "reason": f"종가 손익 {pnl_pct:.2f}% < 허용 {-max_loss_pct:.2f}%"}
        if pnl_pct <= min_close_strength_pct:
            return {"enabled": enabled, "eligible": False, "reason": f"종가 강도 {pnl_pct:.2f}% < 최소 {min_close_strength_pct:.2f}%"}
        if vwap > 0 and current_price < (vwap * min_vwap_ratio):
            return {"enabled": enabled, "eligible": False, "reason": f"종가가 VWAP 대비 약세 ({current_price:.0f} < {vwap * min_vwap_ratio:.0f})"}
        return {"enabled": enabled, "eligible": True, "reason": "종가 강도 유지로 오버나잇 허용"}

    def _normalize_trade_action(self, action=""):
        action = str(action or "").upper().strip()
        if action.startswith("PRE_SELL"):
            return "SELL"
        if action.startswith("BUY"):
            return "BUY"
        if action.startswith("SELL"):
            return "SELL"
        return action

    def _trade_merge_key(self, order_no="", symbol="", action="", created_str="", fallback=""):
        action = self._normalize_trade_action(action)
        created_date = str(created_str or "")[:10].replace("-", "")
        order_no = str(order_no or "").strip()
        symbol = str(symbol or "").strip()
        if order_no != "":
            return f"{symbol}:{action}:{order_no}"
        return str(fallback or f"{created_date}:{symbol}:{action}:local")

    def _round_krw_price(self, value):
        price = self._safe_float(value, 0)
        if price <= 0:
            return 0.0
        tick = 1
        if price < 2000:
            tick = 1
        elif price < 5000:
            tick = 5
        elif price < 20000:
            tick = 10
        elif price < 50000:
            tick = 50
        elif price < 200000:
            tick = 100
        elif price < 500000:
            tick = 500
        else:
            tick = 1000
        return float(int(round(price / float(tick)) * tick))

    def _is_us_market(self, market):
        return str(market or "").upper() in ("US", "NYSE", "NASD", "NASDAQ", "AMEX", "NYS")

    def _is_market_close_approaching(self, market="KS"):
        """장 마감 임박 여부 (강제청산 트리거): 국장 KST 15:10~15:20, 미장 ET 15:40+
        (조기 폐장일은 12:40+)"""
        now = self._now()
        if self._is_us_market(market):
            # KST-13h only holds in summer; after DST ends the window ran an
            # hour late, past the 16:00 ET close.
            et = self._us_et_now()
            minute = et.hour * 60 + et.minute
            close = self._us_close_minutes(et.date())
            # 마감 20분 전 ~ 마감 5분 후: 평일 ET 15:40~16:05, 조기 폐장일 12:40~13:05
            return close - 20 <= minute <= close + 5
        else:
            # 국장: 15:20부터는 종가 단일가라 domestic_market.route가 주문을 거부하고
            # 자동 루프(_daytrade_market_open)도 15:20에 멈춘다. 마감 판단은 그 전에
            # 끝나야 실제로 실행된다. 기본 15:10~15:20.
            start = self._safe_int(self._config("daytrade_ks_close_window_start", "1510"), 1510)
            start = min(max(start, 1400), 1519)
            hhmm = now.hour * 100 + now.minute
            return start <= hhmm < 1520

    def _us_marketable_price(self, price, side):
        """US "market" orders are limits (KIS has no US market order); a limit at
        the last price leaves a stop-loss unfilled once the price moves away."""
        buffer_pct = min(max(self._safe_float(self._config("daytrade_us_limit_buffer_pct", "1.0"), 1.0), 0.0), 5.0)
        factor = 1 + buffer_pct / 100 if side == "BUY" else 1 - buffer_pct / 100
        return self._round_usd_price(self._safe_float(price, 0) * factor)

    def _round_usd_price(self, value):
        """USD 가격: $1 이상은 소수점 2자리, $1 미만은 4자리"""
        price = self._safe_float(value, 0)
        if price <= 0:
            return 0.0
        if price < 1.0:
            return round(price, 4)
        return round(price, 2)

    # -- US automatic exit: deep limit ------------------------------------
    # 12-04 PAPER SMX: a stop-loss limit 1% under the decision price ($3.98
    # for $4.02) never filled as SMX fell to $3.58 within the minute, and each
    # replacement was again 1% under. KIS has no US market order, but a sell
    # limit under the market fills at the best bid, so an automatic exit now
    # goes out well under the current price: in effect a market sell with a
    # floor. Each replacement in the same exit goes deeper, from a fresh
    # quote: 5% -> 8% -> 12% -> 15% (+3, +4, +5 points ...), capped.
    # 12-07 order-safety review: whether an exchange's limit-price protection
    # rejects a limit that far under the market is not confirmed, so LIVE
    # stops at 10% unless set otherwise (PAPER 15%).
    _US_EXIT_BUFFER_DEFAULT = 5.0
    _US_EXIT_BUFFER_CAP_DEFAULT_PAPER = 15.0
    _US_EXIT_BUFFER_CAP_DEFAULT_LIVE = 10.0
    _US_EXIT_BUFFER_HARD_MAX = 20.0   # no setting goes deeper than this

    def _us_exit_buffer_cap(self):
        base = self._us_exit_buffer_base()
        default = self._US_EXIT_BUFFER_CAP_DEFAULT_PAPER if _PAPER_MODE else self._US_EXIT_BUFFER_CAP_DEFAULT_LIVE
        cap = self._safe_float(self._config("daytrade_us_exit_limit_max_buffer_pct", str(default)), default)
        return min(max(cap, base), self._US_EXIT_BUFFER_HARD_MAX)

    # A rejected deep exit (12-07 order-safety review). The broker's own words
    # are judged, not the "(rt_cd=..., price=...)" tail kis_api appends.
    _US_PRICE_REJECT_MARKERS = ("가격", "단가", "호가", "상한", "하한", "price", "PRICE", "Price")
    _US_EXIT_SEND_FAIL_ALERT = 3      # consecutive failed sends of one exit: alert once

    @classmethod
    def _us_price_rejection(cls, message):
        """Whether a failed US sell reads as a rejection of its price."""
        text = str(message or "")
        if "]: " in text:
            text = text.split("]: ", 1)[1]
        text = text.split(" (rt_cd=", 1)[0]
        return any(marker in text for marker in cls._US_PRICE_REJECT_MARKERS)

    def _us_exit_buffer_base(self):
        base = self._safe_float(self._config("daytrade_us_exit_limit_buffer_pct", str(self._US_EXIT_BUFFER_DEFAULT)),
                                self._US_EXIT_BUFFER_DEFAULT)
        return min(max(base, 1.0), self._US_EXIT_BUFFER_HARD_MAX)

    def _us_exit_buffer_pct(self, step=0):
        """Percent under the basis for an automatic US exit; step = how many
        orders of this exit were already cancelled above the market."""
        step = max(0, self._safe_int(step, 0))
        extra = 3 * step + step * (step - 1) / 2   # +3, +4, +5 ... points per replacement
        return round(min(self._us_exit_buffer_base() + extra, self._us_exit_buffer_cap()), 4)

    def _us_exit_limit_price(self, basis, step=0):
        """KIS tick: $0.01 from $1, $0.0001 under $1 (_round_usd_price)."""
        return self._round_usd_price(self._safe_float(basis, 0) * (1 - self._us_exit_buffer_pct(step) / 100))

    # Take-profit / stop-loss per US strategy, as in its backtest
    # (daytrade.py _simulate_us_*_session): (tp key, default, floor, sl key, default, floor).
    _US_EXIT_LEVELS = {
        "us_premarket": ("jackpot_take_profit_pct", 3.0, 0.0, "stop_loss_pct", 8.0, 0.0),
        "us_breakout": ("breakout_take_profit_pct", 4.0, 0.0, "breakout_stop_loss_pct", 2.5, 0.0),
        "us_pullback": ("breakout_take_profit_pct", 3.5, 2.5, "breakout_stop_loss_pct", 2.2, 1.5),
        "us_vwap": ("breakout_take_profit_pct", 3.5, 2.5, "breakout_stop_loss_pct", 2.0, 1.5),
        "us_opening_reclaim": ("breakout_take_profit_pct", 3.8, 2.5, "breakout_stop_loss_pct", 1.8, 1.2),
    }

    _US_RULE_STRATEGIES = ("us_breakout", "us_pullback", "us_vwap", "us_opening_reclaim")

    @staticmethod
    def _us_session_date(moment):
        # Same grouping as Daytrade._rows_to_sessions: KST before 13:00 is the
        # previous US session.
        return (moment - datetime.timedelta(days=1) if moment.hour < 13 else moment).strftime("%Y-%m-%d")

    def _us_rule_replay(self, strategy_id, profile, session):
        """Replay today's closed bars through the backtest's own entry rule.

        Mirrors _simulate_single_position_session_advanced while flat: bars
        without a price only advance prev_bar. The minute still forming is not
        a closed bar, and bars older than five minutes are stale.
        """
        builder = getattr(self.strategy, "_us_session_rules", None)
        rules = builder(strategy_id, profile) if callable(builder) else None
        bars = list((session or {}).get("bars", []) or [])
        now = self._now()
        if bars and str(bars[-1].get("timestamp", ""))[:16] == now.strftime("%Y-%m-%d %H:%M"):
            bars = bars[:-1]
        if not rules or not bars:
            return None
        entry_rule, exit_rule = rules
        state, prev, fired, fired_at = {}, None, False, -1
        for index, row in enumerate(bars):
            if self._safe_float(row.get("close", 0), 0) <= 0:
                prev = row
                continue
            fired = bool(entry_rule(row, prev, index, session, profile, state))
            fired_at = index
            prev = row
        last_time = str(bars[-1].get("timestamp", ""))[:16]
        try:
            age = (now - datetime.datetime.strptime(last_time, "%Y-%m-%d %H:%M")).total_seconds()
        except Exception:
            age = None
        return {"fired": fired and fired_at == len(bars) - 1, "state": state, "exit_rule": exit_rule,
                "last_bar": bars[-1], "prev_bar": bars[-2] if len(bars) > 1 else None,
                "index": len(bars) - 1, "bars": len(bars), "last_time": last_time,
                "session_date": str((session or {}).get("date", "") or ""),
                "stale": age is None or age > 300}

    def _patch_state(self, symbol, market, **fields):
        """Persist a few tracking fields without rewriting the whole state."""
        with self._global_lock("state_io"):
            state_map = self._load_state_map()
            key = self._state_key(symbol, market)
            if key in state_map:
                state_map[key].update(fields)
                self._save_state_map(state_map)

    def _us_rule_exit(self, strategy_id, profile, session, state, avg_price, current_price):
        """The backtest exit rule, or "" to hold.

        With today's bars it sees the latest closed bar's VWAP/MA/RSI/MACD at
        the current price. The exit-only check has no bars: VWAP/MA/RSI terms
        then read as unknown, while the trailing stop and the opening low use
        stored values (the breakout trailing stop needs the high since entry).
        """
        if strategy_id not in self._US_RULE_STRATEGIES or avg_price <= 0 or current_price <= 0:
            return ""
        same_position = abs(self._safe_float(state.get("us_tracking_avg", 0), 0) - avg_price) < 1e-9
        prior_high = self._safe_float(state.get("us_highest_since_entry", 0), 0) if same_position else 0.0
        highest = max(prior_high, avg_price, current_price)
        replay = self._us_rule_replay(strategy_id, profile, session)
        updates = {}
        if replay is not None and not replay["stale"]:
            exit_rule, prev_bar, index = replay["exit_rule"], replay["prev_bar"], replay["index"]
            rule_state = {**replay["state"], "highest_since_entry": highest}
            now_bar = {**replay["last_bar"], "close": current_price}
            opening_low = self._safe_float(replay["state"].get("opening_low", 0), 0)
            if opening_low > 0:
                updates.update(us_opening_low=opening_low, us_opening_low_session=replay["session_date"])
        else:
            builder = getattr(self.strategy, "_us_session_rules", None)
            rules = builder(strategy_id, profile) if callable(builder) else None
            if not rules:
                return ""
            exit_rule, prev_bar, index = rules[1], None, 0
            opening_low = 0.0
            if state.get("us_opening_low_session") == self._us_session_date(self._now()):
                opening_low = self._safe_float(state.get("us_opening_low", 0), 0)
            rule_state = {"opening_low": opening_low, "highest_since_entry": highest}
            now_bar = {"close": current_price}
        if highest != prior_high or not same_position:
            updates.update(us_highest_since_entry=highest, us_tracking_avg=avg_price)
        if updates:
            state.update(updates)
            self._patch_state(state.get("symbol", ""), state.get("market", "US"), **updates)
        if not exit_rule(now_bar, prev_bar, index, session or {}, profile, rule_state, avg_price):
            return ""
        take_profit, stop_loss = self._us_exit_levels(strategy_id, profile)
        if current_price >= avg_price * (1 + take_profit / 100):
            return f"목표 +{take_profit:g}% 달성 전량 청산 (백테스트 규칙)"
        if current_price <= avg_price * (1 - stop_loss / 100):
            return f"손절 -{stop_loss:g}% (백테스트 규칙)"
        return "추세 이탈 청산 (백테스트 규칙: VWAP·시가 저점·트레일링)"

    def _us_exit_levels(self, strategy_id, profile):
        tp_key, tp_default, tp_floor, sl_key, sl_default, sl_floor = self._US_EXIT_LEVELS[strategy_id]
        take_profit = max(tp_floor, self._safe_float((profile or {}).get(tp_key, tp_default), tp_default))
        stop_loss = max(sl_floor, self._safe_float((profile or {}).get(sl_key, sl_default), sl_default))
        return take_profit, stop_loss

    def _auto_stop_level(self, avg_price, stop_loss_pct, market="KS"):
        """KS keeps whole-won rounding; US keeps cents (round() put a $4.90
        entry's 8% stop at $5, above the entry)."""
        if stop_loss_pct <= 0 or avg_price <= 0:
            return 0
        level = avg_price * (1 - stop_loss_pct / 100)
        return self._round_usd_price(level) if self._is_us_market(market) else round(level)

    def _normalize_trigger_price(self, value, market="KS"):
        price = self._safe_float(value, 0)
        if price <= 0:
            return 0.0
        if self._is_us_market(market):
            return self._round_usd_price(price)
        return self._round_krw_price(price)

    def _us_exchange(self, symbol):
        """Use discovered exchange metadata before legacy symbol defaults."""
        normalized = str(symbol or "").strip().upper()
        for item in self.strategy.us_candidate_universe() or []:
            if str(item.get("symbol", "")).strip().upper() == normalized:
                exchange = str(item.get("exchange", "")).upper()
                exchange = {"NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX"}.get(exchange, exchange)
                if exchange in ("NASD", "NYSE", "AMEX"):
                    return exchange
        # Direction ETFs (paper_regime_trend): NYSE Arca listings order as AMEX,
        # like SOXL; an unknown symbol would otherwise default to NASD.
        known_etfs = {"SQQQ": "NASD", "QQQ": "NASD", "SOXX": "NASD", "PSQ": "AMEX", "SH": "AMEX",
                      "SPXU": "AMEX", "SOXS": "AMEX", "QLD": "AMEX", "SSO": "AMEX", "USD": "AMEX"}
        if normalized in known_etfs:
            return known_etfs[normalized]
        # A mover leaves the scan within minutes; its exits keep the venue it
        # was bought on (state), or the one any scan this process saw.
        try:
            held = (self._load_state_map() or {}).get(f"{normalized}.US", {}) or {}
            if str(held.get("us_exchange", "")).upper() in ("NASD", "NYSE", "AMEX"):
                return str(held["us_exchange"]).upper()
        except Exception:
            pass
        booked = str(sys.__dict__.get("_stock8_us_exchange_book", {}).get(normalized, "")).upper()
        if booked in ("NASD", "NYSE", "AMEX"):
            return booked
        nyse_symbols = {"SPY", "GS", "JPM", "BAC", "WMT", "BRK", "XOM", "JNJ", "PG", "V", "MA"}
        sym = str(symbol or "").upper().split(".")[0]
        return "NYSE" if sym in nyse_symbols else "NASD"

    def _is_us_dst(self):
        """미국 DST 여부 (뉴욕 현지시간 기준)"""
        if ZoneInfo is not None:
            now_et = datetime.datetime.now(ZoneInfo("America/New_York"))
            return bool(now_et.dst())
        now_kst = self._now()
        y = now_kst.year
        mar1 = datetime.datetime(y, 3, 1)
        dst_start = mar1 + datetime.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        nov1 = datetime.datetime(y, 11, 1)
        dst_end = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
        return dst_start <= now_kst < dst_end

    def _us_market_open(self):
        """미국 본장 시간 (ET 09:30~16:00, 조기 폐장일은 13:00까지)"""
        if _PAPER_CONTINUOUS:
            return True
        if ZoneInfo is not None:
            now_et = datetime.datetime.now(ZoneInfo("America/New_York"))
        else:
            et_offset = -4 if self._is_us_dst() else -5
            now_et = self._now() + datetime.timedelta(hours=et_offset - 9)
        if now_et.weekday() >= 5 or self._us_holiday_label(now_et):
            return False
        hhmm = now_et.hour * 100 + now_et.minute
        return 930 <= hhmm and now_et.hour * 60 + now_et.minute < self._us_close_minutes(now_et.date())

    def _us_holiday_label(self, now_et):
        """NYSE closure name for this ET date, else "". 11-26 (Thanksgiving)
        PAPER sent RIVN buys every few minutes and KIS answered "모의투자
        영업일이 아닙니다": these checks only knew weekends. The table is
        kis_api.US_MARKET_HOLIDAYS (also used by infinite buy)."""
        try:
            holidays = getattr(self.struct.kis_api, "US_MARKET_HOLIDAYS", None) or {}
            return str(holidays.get(now_et.date().isoformat(), "") or "")
        except Exception:
            return ""

    def _us_close_minutes(self, et_date):
        """Regular-session close in ET minutes for this ET date: 960 (16:00),
        or 780 (13:00) on NYSE early closes (kis_api.US_EARLY_CLOSES). 11-27,
        the day after Thanksgiving, every US close check here still said
        16:00, so the flatten (15:40) and MOC (15:30) came after the 13:00
        close and day trades would have been held over the weekend."""
        try:
            closes = getattr(self.struct.kis_api, "US_EARLY_CLOSES", None)
            text = str((closes if isinstance(closes, dict) else {}).get(et_date.isoformat(), "") or "")
            if text:
                hour, minute = text.split(":")
                value = int(hour) * 60 + int(minute)
                if 9 * 60 + 30 < value < 16 * 60:
                    return value
        except Exception:
            pass
        return 16 * 60

    def _us_et_now(self):
        """Now in ET. Never raises: stop-loss and flatten checks depend on it,
        and _is_us_dst() builds a ZoneInfo outside any try."""
        return self._us_et_from_kst(self._now())

    def _us_et_from_kst(self, moment):
        """A KST moment in ET: aware with tz data, else the naive ET wall time
        by the DST rule (the same kind _us_et_now returns). Never raises."""
        if ZoneInfo is not None:
            try:
                aware = moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                return aware.astimezone(ZoneInfo("America/New_York"))
            except Exception:
                pass
        try:
            dst = self._us_dst_by_rule(moment)
        except Exception:
            dst = False
        return moment - datetime.timedelta(hours=13 if dst else 14)

    @staticmethod
    def _us_dst_by_rule(now_kst):
        """US DST by the calendar rule (second Sunday of March to first Sunday
        of November), for runtimes without tz data."""
        y = now_kst.year
        mar1 = datetime.datetime(y, 3, 1)
        start = mar1 + datetime.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        nov1 = datetime.datetime(y, 11, 1)
        end = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
        return start <= now_kst.replace(tzinfo=None) < end

    def _us_close_shift_minutes(self):
        """How many minutes before 16:00 ET today's US session closes (0
        normally, 180 on a 13:00 early close). Close-relative times move by it."""
        try:
            return max(0, 16 * 60 - self._us_close_minutes(self._us_et_now().date()))
        except Exception:
            return 0

    @staticmethod
    def _hhmm_minutes(text):
        """Minutes since midnight for "HH:MM", else None."""
        try:
            hour, minute = str(text).strip().split(":")
            value = int(hour) * 60 + int(minute)
        except Exception:
            return None
        return value if 0 <= value < 24 * 60 else None

    @classmethod
    def _shift_hhmm(cls, text, delta_minutes):
        """"HH:MM" moved by delta minutes; unparsable text is returned as is."""
        value = cls._hhmm_minutes(text)
        if value is None:
            return text
        total = max(0, min(value + int(delta_minutes), 23 * 60 + 59))
        return f"{total // 60:02d}:{total % 60:02d}"

    def _ks_holiday(self, now_kst):
        try:
            return bool(wiz.model("portal/trading/domestic_market").is_krx_holiday(now_kst))
        except Exception:
            return False

    def _us_premarket_open(self):
        """미국 프리마켓 시간 (ET 04:00~09:30)"""
        if _PAPER_CONTINUOUS:
            return True
        if ZoneInfo is not None:
            now_et = datetime.datetime.now(ZoneInfo("America/New_York"))
        else:
            et_offset = -4 if self._is_us_dst() else -5
            now_et = self._now() + datetime.timedelta(hours=et_offset - 9)
        if now_et.weekday() >= 5 or self._us_holiday_label(now_et):
            return False
        hhmm = now_et.hour * 100 + now_et.minute
        return 400 <= hhmm < 930

    def _us_auto_buy_ready(self, now=None):
        # Intraday orders are not LOC reservations. In particular, opening
        # the regular session must not close the daytrade entry window.
        return self._us_market_open() or self._us_premarket_open()

    def _us_auto_buy_window(self, now=None):
        now = now or self._now()
        ready = self._us_auto_buy_ready(now)
        return {
            "ready": ready,
            "scheduled_at": "미국 프리마켓·정규장",
            "label": "미장 단타 주문 시간",
            "message": ("단타 주문 시간 · 증권사 주문가능액 확인 필요" if ready else "미국 프리마켓·정규장 시작 대기"),
            "current_time": now.strftime("%H:%M KST"),
        }

    _REGIME_REVERSAL_REASON = "지수 VWAP 회복"
    _REGIME_OPEN_REASON = "지수 시가 복귀"
    _REGIME_TREND_END_REASONS = (_REGIME_REVERSAL_REASON, _REGIME_OPEN_REASON)

    def _mark_exit_watch(self, state, reason="", action="", order_no="", closed=None):
        """closed: whether this fill itself sold the whole position (None:
        position_qty decides). A quantity the balance zeroed meanwhile, or a
        sell nobody confirmed, must not close the order history."""
        state["last_exit_watch_at"] = self._timestamp()
        if str(reason or "").startswith(self._REGIME_TREND_END_REASONS):
            # Kept apart from last_exit_reason, which later fill syncs overwrite.
            state["regime_reversal_exit_at"] = state["last_exit_watch_at"]
        if str(action or "").startswith("SELL") and self._safe_int(state.get("position_qty", 0), 0) <= 0:
            state["flat_after_exit_at"] = _clock.time()
            if closed is None or closed:
                # Unlike the grace above, a new entry never clears this:
                # orders before it belong to a closed position.
                state["position_flat_at"] = state["last_exit_watch_at"]
        if reason != "":
            state["last_exit_reason"] = reason
        if action != "":
            state["last_exit_action"] = action
        if order_no != "":
            state["last_exit_order_no"] = order_no

    def _exit_watch_payload(self, state, signal=None):
        signal = signal or {}
        manual_enabled = bool(state.get("manual_sell_enabled", False))
        manual_price = self._safe_float(state.get("manual_sell_target_price", 0), 0)
        stop_enabled = bool(state.get("stop_loss_enabled", False))
        stop_price = self._safe_float(state.get("stop_loss_price", 0), 0)
        qty = self._safe_int(state.get("position_qty", 0), 0)
        active = qty > 0 and ((manual_enabled and manual_price > 0) or (stop_enabled and stop_price > 0))
        targets = []
        if manual_enabled and manual_price > 0:
            targets.append({"type": "manual_sell", "label": "상단 판매가", "price": round(manual_price, 4), "direction": "gte"})
        if stop_enabled and stop_price > 0:
            targets.append({"type": "stop_loss", "label": "하단 손절가", "price": round(stop_price, 4), "direction": "lte"})
        return {
            "mode": "scheduler_watch",
            "active": active,
            "armed": active,
            "position_qty": qty,
            "targets": targets,
            "target_count": len(targets),
            "last_checked_at": state.get("last_exit_watch_at", ""),
            "last_action": state.get("last_exit_action", ""),
            "last_reason": state.get("last_exit_reason", ""),
            "last_order_no": state.get("last_exit_order_no", ""),
            "pending_signal": signal.get("action", "HOLD"),
            "message": "브로커 서버 예약주문이 아니라 스케줄러 감시형 자동청산입니다.",
        }

    def _clear_pending_sell(self, state):
        """사전 예약 매도 상태 초기화"""
        state["pending_sell_order_no"] = ""
        state["pending_sell_price"] = 0
        state["pending_sell_qty"] = 0
        state["pending_sell_type"] = ""
        state["pending_sell_placed_at"] = ""
        state.pop("pending_sell_cancel_requested_order", None)
        state.pop("pending_sell_cancel_requested_at", None)
        state.pop("pending_sell_cancel_attempts", None)
        state.pop("pending_sell_cancel_error", None)
        state.pop("pending_sell_position_before", None)
        state.pop("pending_sell_entry_avg", None)
        # US exit cancel/replace bookkeeping (_us_exit_replace_check).
        state.pop("pending_sell_limit_price", None)
        state.pop("pending_sell_below_limit_since", None)
        state.pop("pending_sell_forced", None)
        state.pop("pending_sell_replaces", None)
        state.pop("pending_sell_cancel_seen_at", None)
        state.pop("pending_sell_cancel_seen_filled", None)
        state.pop("pending_sell_exit_step", None)
        state.pop("pending_sell_exit_started_at", None)
        state.pop("pending_sell_auto_exit", None)
        for key in self._US_EXIT_HOLD_KEYS:
            state.pop(key, None)

    @staticmethod
    def _clear_pending_buy(state):
        state["pending_buy_order_no"] = ""
        state["pending_buy_action"] = ""
        state["pending_buy_qty"] = 0
        state["pending_buy_price"] = 0
        state["pending_buy_placed_at"] = ""
        state.pop("pending_buy_position_before", None)
        state.pop("pending_buy_avg_before", None)

    @staticmethod
    def _normalized_order_no(value):
        """KIS가 선행 0을 생략해도 같은 주문번호로 비교한다."""
        text = str(value or "").strip()
        if text.isdigit():
            return text.lstrip("0") or "0"
        return text.upper()

    def _same_order_no(self, left, right):
        normalized_left = self._normalized_order_no(left)
        normalized_right = self._normalized_order_no(right)
        return normalized_left != "" and normalized_left == normalized_right

    def reconcile_order_history(self, max_dates=2):
        """Read-only broker reconciliation, including fully sold positions.

        Update fill evidence only; holdings remain owned by broker balance sync.
        Batch by date to avoid a separate gateway call for every symbol/order.
        """
        state_map = self._load_state_map()
        dates = sorted({
            str(order.get("timestamp", ""))[:10]
            for state in state_map.values() if not self._is_us_market(state.get("market", "KS"))
            for order in state.get("orders", [])
            if order.get("order_no") and str(order.get("status", "")).upper() not in ("FILLED", "CANCELLED", "EXPIRED_UNVERIFIED")
            and len(str(order.get("timestamp", ""))) >= 10
        })
        updated = 0
        errors = []
        us_pending = [(key, state) for key, state in state_map.items()
                      if self._is_us_market(state.get("market", "KS"))
                      and (state.get("pending_buy_order_no") or state.get("pending_sell_order_no"))]
        # Every US pending order, not the first max_dates: the expiry below
        # runs only here, and an order left out of the pass kept its symbol's
        # exits waiting (12-05 review). They are few; each read is capped at 5 s.
        for key, snapshot in us_pending:
            for side, prefix in (("BUY", "pending_buy"), ("SELL", "pending_sell")):
                original = snapshot.get(prefix + "_order_no")
                if not original:
                    continue
                # Query without the lock, then apply to the current state under
                # it. Merging fields of a snapshot dropped the settlement
                # (realized P&L, holdings, last exit) and kept cleared keys.
                symbol = snapshot.get("symbol", "")
                try:
                    matched = self._query_us_pending_order(snapshot, symbol, side)
                except Exception:
                    matched = None
                balance = self._us_cancel_balance_probe(snapshot, symbol, side, original, matched) if matched else None
                if self._us_pending_followup(key, prefix, side, original, matched, balance) != "moved":
                    updated += 1
        # Oldest unresolved dates first so historical sells do not starve.
        cursor = int(getattr(sys, "_stock8_reconcile_date_cursor", 0)) % max(1, len(dates))
        selected_dates = (dates[cursor:] + dates[:cursor])[:max_dates]
        setattr(sys, "_stock8_reconcile_date_cursor", cursor + len(selected_dates))
        for date in selected_dates:
            try:
                with self._broker().request_options(timeout=5, retries=0):
                    fills = self._broker().get_domestic_fills_for_day(date.replace("-", ""))
            except Exception as exc:
                errors.append({"date": date, "message": str(exc)})
                continue
            indexed = {(str(f.get("symbol", "")), self._normalized_order_no(f.get("order_no"))): f for f in fills}
            settled_day = date < (self._now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            with self._global_lock("state_io"):
                current = self._load_state_map()
                for state in current.values():
                    if self._is_us_market(state.get("market", "KS")):
                        continue
                    for order in state.get("orders", []):
                        if str(order.get("timestamp", ""))[:10] != date:
                            continue
                        fill = indexed.get((str(state.get("symbol", "")), self._normalized_order_no(order.get("order_no"))))
                        if not fill:
                            if settled_day and order.get("order_no") and \
                                    str(order.get("status", "")).upper() not in ("FILLED", "CANCELLED", "EXPIRED_UNVERIFIED"):
                                # 10-22: unverified sells from 09-03/09-22 were
                                # re-queried every minute (117 calls/h). A past
                                # day's history is final; absent means expired.
                                order["status"] = "EXPIRED_UNVERIFIED"
                                updated += 1
                            continue
                        status = self._final_day_order_status(fill, order.get("timestamp", ""))
                        order.update(status=status, filled_qty=self._safe_int(fill.get("filled_qty"), 0),
                                     filled_price=self._safe_float(fill.get("filled_price"), 0), verification="kis")
                        self._book_late_sell_fill(state, order)
                        updated += 1
                        if status in ("FILLED", "CANCELLED"):
                            # A pending order this pass confirms is settled
                            # here when it beats the signal sync: clearing it
                            # alone left 251340 BUY1 (11-10) without a fill row.
                            symbol = str(state.get("symbol", ""))
                            if self._same_order_no(state.get("pending_sell_order_no"), order.get("order_no")):
                                if status != "FILLED":
                                    self._clear_pending_sell(state)
                                else:
                                    self._settle_domestic_pending_sell(state, symbol, order.get("order_no"), fill)
                            if self._same_order_no(state.get("pending_buy_order_no"), order.get("order_no")):
                                if status != "FILLED" or self._settle_domestic_pending_buy(
                                        state, symbol, order.get("order_no"), fill):
                                    self._clear_pending_buy(state)
                self._save_state_map(current)
        result = {"checked_at": self._timestamp(), "updated": updated, "errors": errors, "remaining_dates": len(dates)}
        self._fs().write.json(f"{self._data_root()}/reconciliation.json", result)
        return result

    _US_PENDING_LAST_FILL_ET_HOUR = 20   # after-hours end: no US day order fills later
    _US_PENDING_EXPIRY_GRACE_MIN = 30

    def _us_pending_session_over(self, placed_at, hours=18):
        """Whether a pending US day order's session is over: 30 minutes past
        the first 20:00 ET (after-hours end) after its placement, or 18 h
        after placement, whichever comes first.

        12-05 review: with the 18 h rule alone an exit placed at 15:40 ET that
        the history never listed held the symbol's stop-loss until 09:40 ET
        the next day, past the next open. A US day order cannot fill after
        20:00 ET, so it is now settled before the next session."""
        try:
            placed = datetime.datetime.strptime(str(placed_at or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
        if (self._now().replace(tzinfo=None) - placed).total_seconds() > hours * 3600:
            return True
        try:
            placed_et = self._us_et_from_kst(placed)
            # Wall-clock 20:00 ET: with tz data the offset follows DST.
            cutoff = placed_et.replace(hour=self._US_PENDING_LAST_FILL_ET_HOUR, minute=0, second=0, microsecond=0)
            if placed_et >= cutoff:
                cutoff += datetime.timedelta(days=1)
            return self._us_et_now() >= cutoff + datetime.timedelta(minutes=self._US_PENDING_EXPIRY_GRACE_MIN)
        except Exception:
            return False  # the 18 h rule above still applies

    def _expire_us_pending(self, state, prefix, order_no):
        for order in state.get("orders", []) or []:
            if self._same_order_no(order.get("order_no"), order_no) and \
                    str(order.get("status", "")).upper() not in ("FILLED", "CANCELLED"):
                order["status"] = "EXPIRED_UNVERIFIED"
        if prefix == "pending_sell":
            self._clear_pending_sell(state)
        else:
            self._clear_pending_buy(state)
        try:
            self._append_runtime_log("warning", f"{state.get('symbol', '')} 미장 주문 {order_no}: 세션 종료 후에도 체결 내역이 없어 확인 대기를 정리했습니다 (잔고는 브로커 기준)",
                                     symbol=state.get("symbol", ""), market="US")
        except Exception:
            pass

    def _final_day_order_status(self, matched, placed_at):
        """Status of a domestic order, final once its trading day has closed.

        KRX orders are day orders: in a past day's history the filled quantity
        is final and any remainder expired, yet the query still reports it
        OPEN/PARTIAL (rmn_qty > 0, only an explicit cancel zeroes it). Read
        as-is, an order from a previous day stayed pending forever; for a
        reservation that also kept the stop-loss suspended.
        """
        status = str(matched.get("status", "OPEN") or "OPEN").upper()
        placed_day = str(placed_at or "")[:10]
        if status in ("OPEN", "PARTIAL") and placed_day and placed_day < self._now().strftime("%Y-%m-%d"):
            return "FILLED" if self._safe_int(matched.get("filled_qty", 0), 0) > 0 else "CANCELLED"
        return status

    def _domestic_fills_for_pending(self, symbol, placed_at=""):
        placed_date = str(placed_at or "")[:10].replace("-", "")
        today = self._now().strftime("%Y%m%d")
        if placed_date and placed_date != today and hasattr(self.struct.kis_api, "get_domestic_fills_for_day"):
            return self._broker().get_domestic_fills_for_day(placed_date, symbol=symbol) or []
        return self._broker().get_domestic_fills_today(symbol) or []

    def _mark_state_order_fill(self, state, order_no, fill):
        for order in reversed(list(state.get("orders", []) or [])):
            if not self._same_order_no(order.get("order_no", ""), order_no):
                continue
            order["status"] = str(fill.get("status", "FILLED") or "FILLED").upper()
            order["filled_qty"] = self._safe_int(fill.get("filled_qty", order.get("qty", 0)), 0)
            order["filled_price"] = self._safe_float(fill.get("filled_price", order.get("price", 0)), 0)
            if fill.get("verification") == "kis":
                order["verification"] = "kis"
            self._book_late_sell_fill(state, order)
            break

    def _book_late_sell_fill(self, state, order):
        """Book the part of a sell the immediate fill check did not see.

        10-23 PAPER: a 495-share market sell of 122630 showed 109 filled right
        after submission, so only 109 shares were booked (-129,409). The broker
        filled all 495; reconciliation updated the order to 495 @ 63,554.75 but
        the other 386 shares never reached realized P&L (true loss -588,605).
        Only sells that recorded what they booked (entry_avg/booked_qty) are
        adjusted, so a fill is never booked twice."""
        if not str(order.get("action", "")).upper().startswith("SELL") or "booked_qty" not in order:
            return 0.0
        entry_avg = self._safe_float(order.get("entry_avg", 0), 0)
        filled_qty = self._safe_int(order.get("filled_qty", 0), 0)
        filled_price = self._safe_float(order.get("filled_price", 0), 0)
        booked_qty = self._safe_int(order.get("booked_qty", 0), 0)
        booked_price = self._safe_float(order.get("booked_price", 0), 0)
        if entry_avg <= 0 or filled_price <= 0 or filled_qty <= booked_qty:
            return 0.0
        extra = filled_qty * filled_price - booked_qty * booked_price - entry_avg * (filled_qty - booked_qty)
        self._book_realized(state, extra)
        order["booked_qty"] = filled_qty
        order["booked_price"] = round(filled_price, 4)
        try:
            self._append_runtime_log("info", f"{state.get('symbol', '')} 매도 추가 체결 반영: {booked_qty}주 → {filled_qty}주 · 손익 보정 {round(extra):+,}",
                                     symbol=state.get("symbol", ""), market=state.get("market", "KS"))
        except Exception:
            pass
        return extra

    def _sync_pending_buy(self, state, symbol, market):
        order_no = str(state.get("pending_buy_order_no", "") or "")
        if not order_no:
            return "none"
        if self._is_us_market(market):
            return self._sync_us_pending_order(state, symbol, "BUY")
        try:
            fills = self._domestic_fills_for_pending(symbol, state.get("pending_buy_placed_at", ""))
        except Exception:
            return "open"
        matched = next((row for row in fills if self._same_order_no(row.get("order_no", ""), order_no)), None)
        if not matched:
            return "open"
        status = self._final_day_order_status(matched, state.get("pending_buy_placed_at", ""))
        matched = {**matched, "status": status}
        self._mark_state_order_fill(state, order_no, matched)
        if status in ("FILLED", "CANCELLED"):
            if status == "FILLED" and not self._settle_domestic_pending_buy(state, symbol, order_no, matched):
                return "open"  # no fill quantity/price on the row: keep waiting
            self._clear_pending_buy(state)
            return status.lower()
        return "open"

    def _settle_domestic_pending_buy(self, state, symbol, order_no, matched):
        """Book a domestic buy whose fill was confirmed after submission.

        11-10 PAPER: 251340 BUY1 535 shares filled after the immediate check;
        the pending order was cleared but no fill row was ever written, so
        trade_log kept only the PENDING row (0 shares)."""
        filled_qty = self._safe_int(matched.get("filled_qty", 0), 0)
        filled_price = self._safe_float(matched.get("filled_price", 0), 0)
        if filled_qty <= 0 or filled_price <= 0:
            return False
        action = str(state.get("pending_buy_action", "") or "BUY1").upper()
        current_qty = self._safe_int(state.get("position_qty", 0), 0)
        before = state.get("pending_buy_position_before")
        if before is not None:
            before_qty = max(0, self._safe_int(before, 0))
            target_qty = before_qty + filled_qty
            # The balance sync may already hold the bought shares; never add twice.
            if current_qty < target_qty:
                before_avg = self._safe_float(state.get("pending_buy_avg_before", 0), 0)
                cost = before_avg * before_qty + filled_price * filled_qty
                state["position_qty"] = target_qty
                state["avg_price"] = round(cost / target_qty, 4)
        elif current_qty <= 0:
            state["position_qty"] = filled_qty
            state["avg_price"] = filled_price
        if not state.get("first_buy_date"):
            state["first_buy_date"] = self._now().strftime("%Y%m%d")
        state["carried_overnight"] = False
        state["last_signal"] = action
        state["updated_at"] = self._timestamp()
        order_value = round(filled_price * filled_qty, 2)
        message = (f"{symbol} {action} 실행 | {filled_qty}주 · 체결가 ₩{round(filled_price):,} · "
                   f"체결금액 ₩{round(order_value):,} | 접수 후 체결 확인")
        with self._global_lock("trade_log_fill"):
            if self._trade_log_has_fill(order_no, symbol, "BUY", state.get("pending_buy_placed_at", "")):
                return True
            self._log_execution(
                symbol, action, filled_qty, filled_price,
                {"order_no": str(order_no), "order_type": "MARKET", "price": filled_price, "qty": filled_qty,
                 "market": state.get("market", "KS")},
                message,
                strategy_id=state.get("strategy_id", "vrev"),
                runtime={"action": action, "reason": "접수 후 체결 확인", "order_value": order_value, "realized": 0.0,
                         "post_position_qty": self._safe_int(state.get("position_qty", 0), 0),
                         "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4)},
                name=state.get("name", ""),
                filled_price=filled_price,
                filled_qty=filled_qty,
            )
        return True

    def _sync_us_pending_order(self, state, symbol, side, persist=True):
        """Broker cumulative evidence only: no inferred fills and no retries on
        an empty query. Keeping the order pending prevents replacement orders
        during ambiguity. This sync never cancels. The one automatic cancel of
        a US order is the exit watch's, for an exit resting above the market
        (_us_exit_replace_check), and even then only a broker row read here
        (or by that check) releases the order.

        persist: the row is applied to the stored state under the state lock,
        only while that still waits for this order, and `state` (the caller's
        earlier copy, often read without the order lock) takes exactly what
        changed. Applying it to the copy and storing the copy whole could undo
        a replacement order or cancel attempts the exit watch saved meanwhile
        (12-05 review). persist=False applies it to `state` alone: the MOC
        probe, whose order is not a pending_* field of the stored state."""
        prefix = "pending_buy" if side == "BUY" else "pending_sell"
        order_no = str(state.get(prefix + "_order_no", "") or "")
        if not order_no:
            return "none"
        try:
            matched = self._us_pending_row(state, symbol, side)
        except Exception:
            return "open"
        if not matched:
            return "open"
        balance = self._us_cancel_balance_probe(state, symbol, side, order_no, matched)
        if persist:
            outcome = self._apply_us_pending_evidence_stored(state, symbol, side, order_no, matched, balance=balance)
        else:
            outcome = self._apply_us_pending_evidence(state, symbol, side, order_no, matched, balance=balance)
        return "open" if outcome == "confirming" else outcome

    _US_ABSENT = object()
    # The exit watch's cancel check reads the order's broker row; the signal
    # sync of the same pass (execute_live) takes that row instead of reading
    # the history again: same thread, once, within 10 s (12-05 review).
    _US_ROW_HANDOFF = {}
    _US_ROW_HANDOFF_LOCK = threading.Lock()
    _US_ROW_HANDOFF_SEC = 10

    def _us_row_handoff_key(self, symbol, side, order_no):
        try:
            scope = self._state_path()
        except Exception:
            scope = ""
        return (threading.get_ident(), scope, str(symbol or "").strip().upper(), side,
                self._normalized_order_no(order_no))

    def _us_row_handoff_put(self, symbol, side, order_no, row):
        now = self._now().replace(tzinfo=None)
        cls = type(self)
        with cls._US_ROW_HANDOFF_LOCK:
            book = cls._US_ROW_HANDOFF
            for stale in [key for key, (stamp, _row) in book.items()
                          if not 0 <= (now - stamp).total_seconds() <= cls._US_ROW_HANDOFF_SEC]:
                book.pop(stale, None)
            book[self._us_row_handoff_key(symbol, side, order_no)] = (now, copy.deepcopy(row))

    def _us_pending_row(self, state, symbol, side):
        """This pending order's broker row (None if not listed): the one the
        cancel check read moments ago in this pass, else a new read. Raises
        on a failed read."""
        prefix = "pending_buy" if side == "BUY" else "pending_sell"
        cls = type(self)
        with cls._US_ROW_HANDOFF_LOCK:
            handed = cls._US_ROW_HANDOFF.pop(
                self._us_row_handoff_key(symbol, side, state.get(prefix + "_order_no")), None)
        if handed is not None:
            age = (self._now().replace(tzinfo=None) - handed[0]).total_seconds()
            if 0 <= age <= cls._US_ROW_HANDOFF_SEC:
                return copy.deepcopy(handed[1])
        return self._query_us_pending_order(state, symbol, side)

    def _apply_us_pending_evidence_stored(self, state, symbol, side, order_no, matched, balance=None):
        """_apply_us_pending_evidence on the stored state; see _sync_us_pending_order."""
        prefix = "pending_buy" if side == "BUY" else "pending_sell"
        key = self._state_key(state.get("symbol") or symbol, state.get("market") or "US")
        with self._global_lock("state_io"):
            current = self._state_map_for_update()
            live = current.get(key)
            if not isinstance(live, dict):
                # Nothing stored for the symbol (a state the caller built).
                return self._apply_us_pending_evidence(state, symbol, side, order_no, matched, balance=balance)
            if not self._same_order_no(live.get(prefix + "_order_no"), order_no):
                return "open"  # another pass already moved this order on; its result stands
            before = copy.deepcopy(live)
            outcome = self._apply_us_pending_evidence(live, symbol, side, order_no, matched, balance=balance)
            if live != before:
                current[key] = live
                self._save_state_map(current)
        absent = self._US_ABSENT
        for name in set(before) | set(live):
            if name not in live:
                state.pop(name, None)
            elif before.get(name, absent) != live[name]:
                state[name] = copy.deepcopy(live[name])
        return outcome

    def _us_pending_followup(self, key, prefix, side, order_no, matched, balance=None):
        """Settle one pending US order on the stored state, under the state lock.

        The broker row (None: not listed, or the read failed) goes through the
        same evidence path as every sync. If the order is still open and its
        session is over (_us_pending_session_over) it expires: marked
        EXPIRED_UNVERIFIED and logged, holdings left to the balance sync. A
        failed read never counts as "no order"; only the clock ends it.
        Shared by the PAPER reconcile and the exit watch's follow-up, so one
        fill is booked once. Returns the outcome, "expired", or "moved" when
        the stored state no longer waits for this order."""
        with self._global_lock("state_io"):
            current = self._state_map_for_update()
            state = current.get(key)
            if not isinstance(state, dict) or not self._same_order_no(state.get(prefix + "_order_no"), order_no):
                return "moved"
            before = copy.deepcopy(state)
            outcome = self._apply_us_pending_evidence(state, state.get("symbol", ""), side, order_no, matched,
                                                      balance=balance) if matched else "open"
            if outcome in ("open", "confirming") and self._us_pending_session_over(state.get(prefix + "_placed_at", "")):
                # 10-22: a SPCX sell from 23:06 stayed "pending" with no
                # position left, and every minute re-queried 3 exchanges
                # (168 calls/h, 33 timeouts). US orders are day orders: past
                # 20:30 ET (or 18 h) its session is over: settle it.
                self._expire_us_pending(state, prefix, order_no)
                outcome = "expired"
            if state != before:
                current[key] = state
                self._save_state_map(current)
            return outcome

    # -- follow-up of US orders the exit watch loop does not settle ------------
    _US_FOLLOWUP_MAX_READS = 2    # broker history reads per exit-watch pass (5 s cap each)
    _US_FOLLOWUP_READ_SEC = 60    # per order, while its session runs
    _US_FOLLOWUP_LAST_READ = {}
    _US_FOLLOWUP_LOCK = threading.Lock()

    def _sync_unwatched_us_pending(self):
        """Follow up the US pending orders the exit watch loop does not settle.

        The loop visits held positions only, and in LIVE outside the regular
        session execute_live stops before its sync. A pending buy, a sell whose
        position the balance sync already zeroed, or an order carried over a
        session change would wait for good in LIVE, where no reconciliation
        thread runs (reconcile_order_history is the PAPER worker's), and every
        later order of the symbol would wait behind it (12-05 review).

        Reads only: no order, cancel or retry goes out from here. Each order
        gets its broker row through _us_pending_followup (the PAPER reconcile
        uses the same, so a fill is booked once) or, past its session, the
        expiry. A held position's open sell is left to the loop's own sync
        until its session is over. At most _US_FOLLOWUP_MAX_READS reads per
        pass, each order at most every _US_FOLLOWUP_READ_SEC until it is due
        to expire; orders due to expire first, then those read least recently."""
        summary = {"read": 0, "failed": 0, "settled": 0, "expired": 0, "deferred": 0}
        try:
            state_map = self._load_state_map() or {}
        except Exception:
            return summary
        now = self._now().replace(tzinfo=None)
        try:
            scope = self._state_path()
        except Exception:
            scope = ""
        cls = type(self)
        due = []
        with cls._US_FOLLOWUP_LOCK:
            book = cls._US_FOLLOWUP_LAST_READ
            for stale in [k for k, stamp in book.items() if abs((now - stamp).total_seconds()) > 86400]:
                book.pop(stale, None)
            for key, snapshot in state_map.items():
                snapshot = snapshot or {}
                if not self._is_us_market(snapshot.get("market", "KS")):
                    continue
                held = self._safe_int(snapshot.get("position_qty", 0), 0) > 0
                for side, prefix in (("BUY", "pending_buy"), ("SELL", "pending_sell")):
                    order_no = str(snapshot.get(prefix + "_order_no", "") or "")
                    if not order_no:
                        continue
                    over = self._us_pending_session_over(snapshot.get(prefix + "_placed_at", ""))
                    if side == "SELL" and held and not over:
                        continue  # the loop's execute_live sync reads it every pass
                    read_key = (scope, key, side, self._normalized_order_no(order_no))
                    last = book.get(read_key)
                    if not over and last is not None and 0 <= (now - last).total_seconds() < cls._US_FOLLOWUP_READ_SEC:
                        continue
                    due.append((0 if over else 1, last or datetime.datetime.min, key, snapshot, side, prefix,
                                order_no, read_key))
            due.sort(key=lambda item: (item[0], item[1]))
            summary["deferred"] = max(0, len(due) - cls._US_FOLLOWUP_MAX_READS)
            due = due[:cls._US_FOLLOWUP_MAX_READS]
            for item in due:
                book[item[-1]] = now
        for _over, _last, key, snapshot, side, prefix, order_no, _read_key in due:
            symbol = str(snapshot.get("symbol", "") or str(key).rsplit(".", 1)[0])
            try:
                matched = self._query_us_pending_order(snapshot, symbol, side)
                summary["read"] += 1
            except Exception:
                matched = None  # no evidence either way: only the clock may end the order
                summary["failed"] += 1
            balance = self._us_cancel_balance_probe(snapshot, symbol, side, order_no, matched) if matched else None
            try:
                outcome = self._us_pending_followup(key, prefix, side, order_no, matched, balance)
            except Exception as exc:
                self._log_us_exit_gate("warning", symbol, f"{symbol} 미장 미체결 {order_no} 확인 실패: {exc}")
                continue
            if outcome == "expired":
                summary["expired"] += 1
            elif outcome in ("filled", "cancelled"):
                summary["settled"] += 1
        return summary

    def _query_us_pending_order(self, state, symbol, side):
        """The broker row of this pending US order, or None. Raises on a failed query."""
        import datetime as dt
        prefix = "pending_buy" if side == "BUY" else "pending_sell"
        order_no = str(state.get(prefix + "_order_no", "") or "")
        placed = str(state.get(prefix + "_placed_at", "") or "")[:10]
        date = dt.date.fromisoformat(placed) if placed else self._now().date()
        # Stored timestamps are KST; include the preceding US session date.
        start = (date - dt.timedelta(days=1)).strftime("%Y%m%d")
        end = self._now().strftime("%Y%m%d")
        broker = self._broker()
        # The second look at a cancelled exit (_us_cancel_release_gate) must be
        # a new broker answer: PAPER serves GETs from a read cache (20 s in the
        # US session), longer than the 15 s between the two looks (12-05 re-review).
        second_look = side == "SELL" and bool(state.get("pending_sell_cancel_seen_at"))
        with broker.request_options(timeout=5, retries=0, fresh=True if second_look else None):
            fills = broker.get_overseas_order_history(start_date=start, end_date=end,
                symbol=symbol, exchanges=[self._us_exchange(symbol)], strict=True)
        rows = [row for row in fills if self._same_order_no(row.get("order_no"), order_no)
                and str(row.get("symbol", "")).upper() == str(symbol).upper()
                and str(row.get("side", "")).upper() == side]
        # Rows come oldest first and KIS numbers orders per day: the latest
        # row is this order, an older one may be a previous day's.
        return rows[-1] if rows else None

    def _apply_us_pending_evidence(self, state, symbol, side, order_no, matched, balance=None):
        """Apply one broker row to the pending US order:
        'open' | 'confirming' | 'filled' | 'cancelled'.

        'confirming': the end row of an exit the exit watch asked to cancel,
        held until _us_cancel_release_gate passes. The order stays pending
        (callers treat it as open), so nothing else is sent for the symbol."""
        previous = next((row for row in state.get("orders", [])
                         if self._same_order_no(row.get("order_no"), order_no)), {})
        if self._safe_int(matched.get("filled_qty", 0), 0) < self._safe_int(previous.get("filled_qty", 0), 0):
            return "open"  # Never regress a cumulative fill on a stale query.
        status = str(matched.get("status", "OPEN")).upper()
        if side == "SELL":
            remaining = self._us_cancel_remaining(state, side, order_no, matched)
            if remaining and not self._us_cancel_release_gate(state, symbol, order_no, matched, remaining, balance):
                return "confirming"
            if status not in ("FILLED", "CANCELLED"):
                # Listed open again: an earlier end row proved nothing.
                state.pop("pending_sell_cancel_seen_at", None)
                state.pop("pending_sell_cancel_seen_filled", None)
        self._mark_state_order_fill(state, order_no, matched)
        previous["verification"] = "kis"
        if status not in ("FILLED", "CANCELLED"):
            return "open"
        filled_qty = self._safe_int(matched.get("filled_qty", 0), 0)
        settle = self._settle_us_pending_sell if side == "SELL" else self._settle_us_pending_buy
        if filled_qty > 0 and not settle(state, symbol, order_no, matched):
            return "open"  # a fill without a price books nothing: keep waiting
        if side == "SELL" and self._same_order_no(state.get("pending_sell_cancel_requested_order"), order_no):
            self._log_us_exit_cancel_outcome(state, symbol, order_no, status, filled_qty)
        if side == "SELL":
            self._clear_pending_sell(state)
        else:
            self._clear_pending_buy(state)
        return status.lower()

    @staticmethod
    def _us_fees(entry_price, exit_price, qty):
        """KIS US: 0.25% each side plus the SEC fee ($8 per $1M) on the sale."""
        buy_fee = entry_price * qty * 0.0025
        sell_fee = exit_price * qty * 0.0025 + exit_price * qty / 1_000_000 * 8.0
        return round(buy_fee + sell_fee, 4)

    def _settle_us_pending_sell(self, state, symbol, order_no, matched):
        """Book a US sell once the broker reports its fill.

        11-13 PAPER: SSO, ENGN, INGM, CLS, SM and WTI filled at KIS, but the US
        path only updated the state file: trade_log kept the PENDING rows (the
        verifier saw 0 shares) and realized P&L was never booked, so the daily
        loss limit could not see US losses. Counted from the quantity held at
        order time, so a balance sync that already applied the fill is not
        subtracted again (TQQQ: 1,128 rejected SELL_FULL retries)."""
        filled_qty = self._safe_int(matched.get("filled_qty", 0), 0)
        filled_price = self._safe_float(matched.get("filled_price", 0), 0)
        if filled_qty <= 0 or filled_price <= 0:
            return False
        entry_avg = (self._safe_float(state.get("pending_sell_entry_avg", 0), 0)
                     or self._safe_float(state.get("avg_price", 0), 0))
        current_qty = self._safe_int(state.get("position_qty", 0), 0)
        before = state.get("pending_sell_position_before")
        # Without the quantity at order time the balance sync owns holdings.
        new_qty = min(current_qty, max(0, self._safe_int(before, 0) - filled_qty)) if before is not None else current_qty
        realized = (filled_price - entry_avg) * filled_qty if entry_avg > 0 else 0.0
        self._book_realized(state, realized)
        if entry_avg > 0:
            # Later fill evidence for this order books only what is new.
            for order in reversed(list(state.get("orders", []) or [])):
                if self._same_order_no(order.get("order_no", ""), order_no):
                    order.update(entry_avg=round(entry_avg, 4), booked_qty=filled_qty,
                                 booked_price=round(filled_price, 4))
                    break
        state["position_qty"] = new_qty
        if new_qty == 0:
            state["avg_price"] = 0.0
            state["buy1_used"] = False
            state["buy2_used"] = False
            state["first_buy_date"] = ""
            state["carried_overnight"] = False
        exit_action = self._pending_sell_exit_action(state)
        state["last_exit_price"] = round(filled_price, 4)
        reason = f"미장 매도 체결 확인 ${filled_price:,.2f}"
        self._mark_exit_watch(state, reason=reason, action=exit_action, order_no=order_no,
                              closed=before is not None and self._safe_int(before, 0) - filled_qty <= 0)
        gross = round(realized, 4)
        fees = self._us_fees(entry_avg, filled_price, filled_qty) if entry_avg > 0 else 0.0
        message = (f"{symbol} {exit_action} 실행 | {filled_qty}주 · ${filled_price:.2f} | 손익 ${gross:+.2f} | "
                   f"수수료 ${fees:.4f} | 순손익 ${gross - fees:+.2f} | 접수 후 체결 확인")
        with self._global_lock("trade_log_fill"):
            if self._trade_log_has_fill(order_no, symbol, "SELL", state.get("pending_sell_placed_at", "")):
                return True
            self._log_execution(
                symbol, exit_action, filled_qty, filled_price,
                {"order_no": str(order_no), "order_type": "MARKET", "price": filled_price, "qty": filled_qty,
                 "market": "US"},
                message,
                strategy_id=state.get("strategy_id", "us_premarket"),
                runtime={"action": exit_action, "reason": reason, "risk_status": "SAFE", "market": "US",
                         "order_value": round(filled_price * filled_qty, 2), "realized": round(realized, 4),
                         "post_position_qty": new_qty,
                         "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4)},
                name=state.get("name", ""),
                filled_price=filled_price,
                filled_qty=filled_qty,
            )
        return True

    def _settle_us_pending_buy(self, state, symbol, order_no, matched):
        """Book a US buy once the broker reports its fill (one trade_log row)."""
        filled_qty = self._safe_int(matched.get("filled_qty", 0), 0)
        filled_price = self._safe_float(matched.get("filled_price", 0), 0)
        if filled_qty <= 0 or filled_price <= 0:
            return False
        action = str(state.get("pending_buy_action", "") or "BUY1").upper()
        current_qty = self._safe_int(state.get("position_qty", 0), 0)
        before = state.get("pending_buy_position_before")
        if before is not None:
            before_qty = max(0, self._safe_int(before, 0))
            target_qty = before_qty + filled_qty
            # The balance sync may already hold the bought shares; never add twice.
            if current_qty < target_qty:
                before_avg = self._safe_float(state.get("pending_buy_avg_before", 0), 0)
                state["position_qty"] = target_qty
                state["avg_price"] = round((before_avg * before_qty + filled_price * filled_qty) / target_qty, 4)
        if not state.get("first_buy_date"):
            state["first_buy_date"] = self._now().strftime("%Y%m%d")
        state["carried_overnight"] = False
        state["last_signal"] = action
        state["updated_at"] = self._timestamp()
        order_value = round(filled_price * filled_qty, 2)
        message = (f"{symbol} {action} 실행 | {filled_qty}주 · ${filled_price:.2f} · 체결금액 ${order_value:.2f} | "
                   f"접수 후 체결 확인")
        with self._global_lock("trade_log_fill"):
            if self._trade_log_has_fill(order_no, symbol, "BUY", state.get("pending_buy_placed_at", "")):
                return True
            self._log_execution(
                symbol, action, filled_qty, filled_price,
                {"order_no": str(order_no), "order_type": "MARKET", "price": filled_price, "qty": filled_qty,
                 "market": "US"},
                message,
                strategy_id=state.get("strategy_id", "us_premarket"),
                runtime={"action": action, "reason": "접수 후 체결 확인", "market": "US", "order_value": order_value,
                         "realized": 0.0, "post_position_qty": self._safe_int(state.get("position_qty", 0), 0),
                         "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4)},
                name=state.get("name", ""),
                filled_price=filled_price,
                filled_qty=filled_qty,
            )
        return True

    def _open_sell_orders(self, symbol):
        rows = []
        try:
            fills = self._broker().get_domestic_fills_today(symbol) or []
        except Exception:
            return rows
        for item in fills:
            if str(item.get("symbol", "")) != str(symbol):
                continue
            if str(item.get("side", "")) != "SELL":
                continue
            if str(item.get("status", "")) not in ["OPEN", "PARTIAL"]:
                continue
            if self._safe_int(item.get("rmn_qty", 0), 0) <= 0:
                continue
            rows.append(item)
        return rows

    def _cancel_open_sell_orders(self, symbol):
        cancelled = []
        for item in self._open_sell_orders(symbol):
            order_no = str(item.get("order_no", "") or "")
            qty = self._safe_int(item.get("rmn_qty", 0), 0)
            if order_no == "" or qty <= 0:
                continue
            try:
                self._broker().cancel_domestic_order(order_no, symbol, qty)
                cancelled.append({"order_no": order_no, "qty": qty})
            except Exception:
                continue
        if len(cancelled) > 0:
            self._invalidate_kis_cache()
        return cancelled

    def _sync_pending_sell(self, state, symbol, market, current_price=0):
        """
        사전 예약 매도 주문 체결 여부 확인 + 가격 이탈 시 자동 취소.
        Returns: "none" | "open" | "filled" | "cancelled"
        """
        order_no = state.get("pending_sell_order_no", "")
        if not order_no:
            return "none"
        if self._is_us_market(market):
            return self._sync_us_pending_order(state, symbol, "SELL")

        # 체결 내역 조회
        try:
            fills = self._domestic_fills_for_pending(symbol, state.get("pending_sell_placed_at", ""))
        except Exception:
            return "open"  # API 실패 → 대기 유지

        matched = None
        for fill in fills:
            if self._same_order_no(fill.get("order_no", ""), order_no):
                matched = fill
                break

        if matched:
            status = self._final_day_order_status(matched, state.get("pending_sell_placed_at", ""))
            matched = {**matched, "status": status}
            # Preserve executed shares even if the remainder is cancelled.
            # History consumes cumulative broker fills, not requested quantity.
            self._mark_state_order_fill(state, order_no, matched)
            if status == "FILLED":
                return "filled" if self._settle_domestic_pending_sell(state, symbol, order_no, matched) else "open"
            elif status == "CANCELLED":
                if self._pending_sell_is_reservation(state):
                    state["reservation_cancelled_at"] = self._now().isoformat()
                self._clear_pending_sell(state)
                return "cancelled"
            elif status == "PARTIAL":
                return "open"  # 부분 체결 중 → 대기

        # A pending market exit (stop-loss, close rule, ...) is never cancelled
        # for price drift: cancelling it would re-open the risk it was closing.
        if not self._pending_sell_is_reservation(state):
            return "open"

        # OPEN 또는 조회 미매칭 → 가격 이탈 체크
        pending_price   = self._safe_float(state.get("pending_sell_price", 0), 0)
        cancel_threshold = pending_price * 0.990  # 예약가 대비 1% 이상 하락 시 취소
        if pending_price > 0 and current_price > 0 and current_price < cancel_threshold:
            self._request_pending_sell_cancel(state, symbol)
            # Acceptance is not final cancellation. Keep tracking until the
            # broker's fill query confirms CANCELLED or FILLED on a later pass.
            return "open"

        return "open"

    def _settle_domestic_pending_sell(self, state, symbol, order_no, matched):
        """Book a domestic sell whose final fill was confirmed after submission.

        Realized P&L uses the entry average saved at order time and the
        position is counted from the quantity held then: the balance sync may
        already have removed the sold shares (and zeroed avg_price), which made
        the old path book 0 or subtract the fill twice. Clears the pending sell
        and returns True; returns False (still pending) when the broker row
        carries no fill quantity or price.
        """
        filled_qty = self._safe_int(matched.get("filled_qty", 0), 0)
        filled_price = self._safe_float(matched.get("filled_price", 0), 0)
        if filled_qty <= 0 or filled_price <= 0:
            return False
        pending_at = str(state.get("pending_sell_placed_at", "") or "")
        has_later_buy = any(
            str((item or {}).get("timestamp", "") or "") > pending_at
            and self._normalize_trade_action((item or {}).get("action", "")) == "BUY"
            for item in list(state.get("orders", []) or [])
        )
        if has_later_buy:
            # The broker has already replaced yesterday's sold position
            # with a newer buy. Mark the old sell as filled for FIFO
            # history without subtracting it from today's holdings.
            state["last_exit_action"] = "SELL_FULL"
            state["last_exit_reason"] = f"과거 매도 체결 확인 ₩{round(filled_price):,}"
            state["last_exit_order_no"] = str(order_no)
            self._clear_pending_sell(state)
            return True
        entry_avg = (self._safe_float(state.get("pending_sell_entry_avg", 0), 0)
                     or self._safe_float(state.get("avg_price", 0), 0))
        current_qty = self._safe_int(state.get("position_qty", 0), 0)
        before = state.get("pending_sell_position_before")
        if before is not None:
            new_qty = min(current_qty, max(0, self._safe_int(before, 0) - filled_qty))
        else:
            new_qty = max(0, current_qty - filled_qty)
        realized = (filled_price - entry_avg) * filled_qty if filled_price > 0 and entry_avg > 0 else 0
        self._book_realized(state, realized)
        if entry_avg > 0 and filled_price > 0:
            # Later fill evidence for this order books only what is new.
            for order in reversed(list(state.get("orders", []) or [])):
                if self._same_order_no(order.get("order_no", ""), order_no):
                    order.update(entry_avg=round(entry_avg, 4), booked_qty=filled_qty,
                                 booked_price=round(filled_price, 4))
                    break
        state["position_qty"] = new_qty
        if new_qty == 0:
            state["avg_price"] = 0.0
            state["buy1_used"] = False
            state["buy2_used"] = False
            state["first_buy_date"] = ""
            state["carried_overnight"] = False
        # Record the real exit kind. Labelling every confirmed fill as
        # PRE_SELL_JACKPOT hid it from _reentry_cooldown_status (which
        # only looks at SELL_*) and from the profit re-entry guard, so a
        # confirmed stop-loss or jackpot fill allowed immediate re-entry.
        exit_action = self._pending_sell_exit_action(state)
        is_reservation = self._pending_sell_is_reservation(state)
        exit_reason = (
            f"사전 예약 지정가 매도 체결 ₩{round(filled_price):,}"
            if is_reservation
            else f"{exit_action} 시장가 매도 체결 확인 ₩{round(filled_price):,}"
        )
        state["last_exit_price"] = round(filled_price, 4)
        self._mark_exit_watch(state, reason=exit_reason, action=exit_action, order_no=str(order_no),
                              closed=before is not None and self._safe_int(before, 0) - filled_qty <= 0)
        with self._global_lock("trade_log_fill"):
            if not self._trade_log_has_fill(order_no, symbol, "SELL", state.get("pending_sell_placed_at", "")):
                name = state.get("name", "")
                gross = round(realized)
                fees = (round(entry_avg * filled_qty * self._KR_FEE_RATE)
                        + round(filled_price * filled_qty * self._kr_sell_fee_rate(symbol, name)))
                self._log_execution(
                    symbol,
                    exit_action,
                    filled_qty,
                    filled_price,
                    {
                        "order_no": str(order_no),
                        "order_type": "LIMIT" if is_reservation else "MARKET",
                        "price": filled_price,
                        "qty": filled_qty,
                        "market": state.get("market", "KS"),
                    },
                    f"{symbol} {exit_action} 실행 | {filled_qty}주 · 체결가 ₩{round(filled_price):,} | "
                    f"손익 ₩{gross:+,} | 수수료 ₩{fees:,} | 순손익 ₩{gross - fees:+,} | {exit_reason}",
                    strategy_id=state.get("strategy_id", "vrev"),
                    runtime={
                        "action": exit_action,
                        "reason": exit_reason,
                        "risk_status": "SAFE",
                        "order_value": round(filled_price * filled_qty, 2),
                        "realized": round(realized, 2),
                        "post_position_qty": new_qty,
                        "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
                    },
                    name=name,
                    filled_price=filled_price,
                    filled_qty=filled_qty,
                )
        self._clear_pending_sell(state)
        return True

    @staticmethod
    def _pending_sell_is_reservation(state):
        """True for the resting jackpot limit reservation (legacy rows had no type).
        Market exits that are only awaiting fill confirmation carry their action
        (SELL_STOP_LOSS, SELL_FULL, ...) as pending_sell_type."""
        return str((state or {}).get("pending_sell_type", "") or "").upper() in ("", "JACKPOT")

    def _reservation_rearm_ready(self, state):
        """Back off resting limits after cancellation; never delay risk exits."""
        value = state.get("reservation_cancelled_at")
        if not value:
            return True
        try:
            elapsed = (self._now() - datetime.datetime.fromisoformat(value)).total_seconds()
            return elapsed >= 300
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _pending_sell_exit_action(state):
        pending_type = str((state or {}).get("pending_sell_type", "") or "").upper()
        return pending_type if pending_type.startswith("SELL") else "SELL_FULL"

    _CANCEL_RETRY_SEC = 30
    _CANCEL_MAX_ATTEMPTS = 10

    def _request_pending_sell_cancel(self, state, symbol):
        """Request the cancel; only a later broker observation releases the order.

        A failed request is retried, at most every _CANCEL_RETRY_SEC and
        _CANCEL_MAX_ATTEMPTS times. Callers run only after a sync still shows
        the order open, so a retry acts on broker evidence that the cancel did
        not take (a timeout may hide an accepted one; re-cancelling a cancelled
        order is just rejected). It never frees the shares for a second sell.
        Before, one rejected request (e.g. a rate limit) left the reservation
        resting and the stop-loss suspended for the rest of the session.
        """
        order_no = str(state.get("pending_sell_order_no", "") or "")
        qty = self._safe_int(state.get("pending_sell_qty", 0), 0)
        if not order_no or qty <= 0:
            return
        attempts = 0
        if self._same_order_no(state.get("pending_sell_cancel_requested_order", ""), order_no):
            if not state.get("pending_sell_cancel_error"):
                return
            attempts = self._safe_int(state.get("pending_sell_cancel_attempts", 1), 1)
            if attempts >= self._CANCEL_MAX_ATTEMPTS:
                return
            try:
                last = datetime.datetime.strptime(str(state.get("pending_sell_cancel_requested_at", ""))[:19], "%Y-%m-%d %H:%M:%S")
                if (self._now() - last).total_seconds() < self._CANCEL_RETRY_SEC:
                    return
            except ValueError:
                pass
        state["pending_sell_cancel_requested_order"] = order_no
        state["pending_sell_cancel_requested_at"] = self._timestamp()
        state["pending_sell_cancel_attempts"] = attempts + 1
        try:
            self._broker().cancel_domestic_order(order_no, symbol, qty)
            state["pending_sell_cancel_error"] = ""
        except Exception as exc:
            # Timeout can mean the broker accepted it but the response was lost.
            # Never release a replacement sell here; retry only after a later
            # sync still shows the order open.
            state["pending_sell_cancel_error"] = str(exc)[:160] or type(exc).__name__

    # -- US exit cancel/replace -------------------------------------------
    # 12-04 PAPER SMX (159 shares, avg $4.63, times KST). A US "market" exit is
    # a limit at the decision price -1% (_us_marketable_price). The 05:41
    # SELL_FULL went out at $4.71 while SMX traded $4.47-4.52 and never
    # filled; the 23:36 SELL_STOP_LOSS went out at $3.98 and SMX fell to $3.58
    # within the minute. Both orders were only queried, never cancelled, so
    # the position stayed open and every later exit waited behind them until
    # the day order expired. Now an automatic exit whose limit stays above a
    # fresh quote is cancelled. Only the broker's CANCELLED/FILLED row releases
    # it (_apply_us_pending_evidence); the next exit watch then sells what the
    # balance still holds, priced from the current quote.
    #
    # 12-07 (user: "deep limit, unlimited re-orders"): the exit goes out 5%
    # under the market and each replacement deeper (_us_exit_buffer_pct).
    # Since a limit that deep is under the market unless the price has
    # already fallen more than the buffer, a quote under it is a real fast
    # fall, so the waits are short: 20 s for the order (KIS's fill notice
    # comes within seconds; the cancel of a filled order is refused and the
    # FILLED row books it), then 10 s of fresh quotes under the limit (one or
    # two LIVE exit-watch passes; PAPER's 20 s quote cache can make a cancel
    # come early, never a second sell). The daily cap of 4 replacements is
    # gone: it stopped the stop-loss mid-fall. What still bounds the loop:
    # every replacement waits for the broker's CANCELLED/FILLED row read
    # twice plus a balance read (_us_cancel_release_gate), at most one cancel
    # per 30 s per symbol, and an owner alert at 10 a day and when an exit
    # stays unfilled for 5 minutes.
    _US_EXIT_REPLACE_MIN_AGE_SEC = 20    # the order (and KIS's fill notice) gets this long
    _US_EXIT_REPLACE_BELOW_SEC = 10      # every fresh quote below the limit for this long
    _US_EXIT_CANCEL_RETRY_SEC = 30       # after a failed cancel request
    _US_EXIT_CANCEL_RECHECK_SEC = 90     # after an accepted one the broker still lists open
    _US_EXIT_CANCEL_MAX_ATTEMPTS = 3     # cancel requests per order
    _US_EXIT_REPLACE_MIN_GAP_SEC = 30    # between cancels of two orders of one symbol
    _US_EXIT_REPLACE_ALERT_PER_DAY = 10  # replacements of one symbol in a session: alert once, keep going
    _US_EXIT_UNFILLED_ALERT_MIN = 5      # an exit unfilled this long in the regular session: alert once
    _US_EXIT_REPLACE_BASIS_TTL_SEC = 900
    _US_EXIT_CHAIN_SEC = 120             # a sell this soon after a cancelled exit's release continues it
    _US_EXIT_QUOTE_FLOOR = 0.9           # a basis quote under 90% of its reference is not used
    # Carried from a cancelled exit to its replacement (popped when it goes out).
    _US_EXIT_REPLACE_MARKER_KEYS = ("us_exit_replace_order", "us_exit_replace_quote", "us_exit_replace_at",
                                    "us_exit_replace_step", "us_exit_replace_started", "us_exit_replace_shallow")

    def _us_exit_replace_enabled(self):
        # On by default in LIVE and PAPER (12-05: the same protection is
        # wanted for LIVE US). LIVE runs it only once its US lane is on.
        value = str(self._config("daytrade_us_exit_replace_enabled", "true") or "true").strip().lower()
        return value not in ("0", "false", "no", "off")

    def _us_regular_session_now(self):
        """The real ET regular session, PAPER_CONTINUOUS ignored: a US day order
        fills only then, so a quote outside it proves nothing about the order."""
        et = self._us_et_now()
        if et.weekday() >= 5 or self._us_holiday_label(et):
            return False
        minute = et.hour * 60 + et.minute
        return 9 * 60 + 30 <= minute < self._us_close_minutes(et.date())

    def _seconds_since(self, stamp):
        """Seconds from a stored KST "%Y-%m-%d %H:%M:%S" stamp to now, None if unreadable."""
        try:
            then = datetime.datetime.strptime(str(stamp or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return (self._now().replace(tzinfo=None) - then).total_seconds()

    def _us_stamp_in_current_session(self, stamp):
        """Whether a stored KST stamp lies in today's US regular session so far
        (ET date of now, 09:30 ET on, not in the future)."""
        try:
            then = datetime.datetime.strptime(str(stamp or "")[:19], "%Y-%m-%d %H:%M:%S")
            then_et, now_et = self._us_et_from_kst(then), self._us_et_now()
            if then_et.date() != now_et.date() or then_et > now_et:
                return False
            return then_et.hour * 60 + then_et.minute >= 9 * 60 + 30
        except Exception:
            return False

    @staticmethod
    def _us_exit_replace_eligible(state):
        """A US exit sell of the strategy awaiting its fill: not manual, MOC
        or forced. The screen's signal button's sell qualifies too (12-07
        re-review: left resting it blocked the exit watch's stop-loss); it
        stays at 1% under the quote (_us_exit_shallow)."""
        state = state or {}
        if not state.get("pending_sell_order_no") or state.get("pending_buy_order_no") or state.get("pending_sell_forced"):
            return False
        kind = str(state.get("pending_sell_type", "") or "").upper()
        return kind.startswith("SELL_") and kind != "SELL_MOC" and not kind.startswith("SELL_MANUAL")

    def _us_exit_pending_limit(self, state):
        limit = self._safe_float(state.get("pending_sell_limit_price", 0), 0)
        if limit > 0:
            return limit
        # Orders placed before the limit was stored: the price they were sent at.
        return self._us_marketable_price(state.get("pending_sell_price", 0), "SELL")

    def _us_fresh_quote(self, symbol):
        """KIS last price, or 0.0; never the balance's evaluation price (the
        KIS US price API used here has no bid). PAPER answers GETs from a read
        cache (20 s during the US session), so there the quote may be up to
        20 s old: a stale low quote can only cancel early and price deeper,
        and the broker's own limit check (order_price vs quote) stops a cancel
        of a limit already under the market."""
        broker = self._broker()
        try:
            with broker.request_options(timeout=5, retries=0):
                quote = broker.get_current_price(symbol, exchange=self._us_exchange(symbol)) or {}
        except Exception:
            return 0.0
        return max(0.0, self._safe_float(quote.get("price", 0), 0))

    def _us_exit_replace_save(self, key, order_no, mutate):
        """Apply mutate(state) to the stored state while it still waits for
        order_no. Queries and cancels run outside the state lock; merging a
        stale copy back would undo what a concurrent sync settled."""
        with self._global_lock("state_io"):
            current = self._state_map_for_update()
            live = current.get(key)
            if not isinstance(live, dict) or not self._same_order_no(live.get("pending_sell_order_no"), order_no):
                return False
            mutate(live)
            current[key] = live
            self._save_state_map(current)
            return True

    def _us_exit_replace_check(self, symbol):
        """Cancel an automatic US exit whose limit stays above the market.

        Runs from the US exit watch only (so OFF stays a no-op). It never
        sells and never releases the order: the broker's CANCELLED or FILLED
        row does, through the same evidence path as every pending US order.
        Returns what it did, for the watch result."""
        symbol = str(symbol or "").strip().upper()
        if not symbol or not self._us_exit_replace_enabled() or not self._exit_watch_switch_on("US"):
            return "off"
        try:
            if self._is_infinite_buy_symbol(symbol, "US"):
                return "excluded"
        except Exception:
            return "excluded"
        lock = self._global_lock(f"order:US:{symbol}")
        if not lock.acquire(blocking=False):
            return "busy"
        try:
            return self._us_exit_replace_locked(symbol)
        finally:
            lock.release()

    def _us_exit_replace_locked(self, symbol):
        key = self._state_key(symbol, "US")
        state = dict((self._load_state_map() or {}).get(key) or {})
        eligible = self._us_exit_replace_eligible(state)
        order_no = str(state.get("pending_sell_order_no", "") or "")
        kind = str(state.get("pending_sell_type", "") or "").upper()
        # The unfilled alert covers every resting sell but the MOC guard
        # (which rests until the close by design), before the eligibility
        # test (12-07 re-review).
        if not order_no or kind == "SELL_MOC":
            return "none"
        if not self._us_regular_session_now():
            return "market_closed" if eligible else "none"
        if self._us_pending_session_over(state.get("pending_sell_placed_at", "")):
            # A day order past its session (a carried one): nothing is left at
            # the broker to cancel. The follow-up of this pass expires it.
            return "session_over" if eligible else "none"
        self._us_exit_unfilled_alert(key, state, symbol, order_no)
        if not eligible:
            return "none"
        age = self._seconds_since(state.get("pending_sell_placed_at"))
        if age is None or age < self._US_EXIT_REPLACE_MIN_AGE_SEC:
            return "young"
        day = self._us_session_date(self._now().replace(tzinfo=None))
        if self._same_order_no(state.get("pending_sell_cancel_requested_order"), order_no):
            if state.get("pending_sell_cancel_seen_at"):
                return "cancel_confirming"  # the broker showed it ended; the sync's second look decides
            since = self._seconds_since(state.get("pending_sell_cancel_requested_at"))
            wait = self._US_EXIT_CANCEL_RETRY_SEC if state.get("pending_sell_cancel_error") else self._US_EXIT_CANCEL_RECHECK_SEC
            if since is not None and since < wait:
                return "cancel_wait"
            attempts = self._safe_int(state.get("pending_sell_cancel_attempts", 0), 0)
            if attempts >= self._US_EXIT_CANCEL_MAX_ATTEMPTS:
                self._append_runtime_log(
                    "warning", f"{symbol} 청산 주문 {order_no}: 취소 요청 {attempts}회에도 브로커 취소 확인이 없어 더 요청하지 않습니다. "
                               "체결·취소 확인 또는 세션 만료(주문 후 첫 20:30 ET 또는 18시간)까지 대기합니다.",
                    symbol=symbol, market="US", dedup_sec=1800)
                self._us_exit_hold_save(key, state, symbol, order_no,
                                        f"취소 요청 {attempts}회에도 브로커 취소 확인 없음 · 체결·취소 확인 또는 만료까지 손절 보류")
                return "cancel_capped"
        else:
            # No daily cap (12-07). A runaway guard instead: one cancel per
            # _US_EXIT_REPLACE_MIN_GAP_SEC per symbol, whichever order it was.
            gap = self._seconds_since(state.get("us_exit_replace_last_at"))
            if gap is not None and 0 <= gap < self._US_EXIT_REPLACE_MIN_GAP_SEC:
                return "replace_gap"
        quote = self._us_fresh_quote(symbol)
        limit = self._us_exit_pending_limit(state)
        if quote <= 0 or limit <= 0:
            return "no_quote"  # an unknown price neither starts nor resets the clock
        if quote >= limit:
            if state.get("pending_sell_below_limit_since"):
                self._us_exit_replace_save(key, order_no, lambda live: live.pop("pending_sell_below_limit_since", None))
            return "marketable"
        # The clock counts only within this regular session: a start left from
        # an earlier session (a carried order) proves nothing now (12-05 review).
        below_since = state.get("pending_sell_below_limit_since")
        below_for = self._seconds_since(below_since) if self._us_stamp_in_current_session(below_since) else None
        if below_for is None:
            stamp = self._timestamp()
            self._us_exit_replace_save(key, order_no, lambda live: live.update(pending_sell_below_limit_since=stamp))
            return "below_limit"
        if below_for < self._US_EXIT_REPLACE_BELOW_SEC:
            return "below_limit"
        # Cancel only what the broker itself still lists as open. A failed
        # query or a missing row is no evidence either way: keep waiting.
        try:
            matched = self._query_us_pending_order(state, symbol, "SELL")
        except Exception:
            return "query_failed"
        # The signal sync of this same pass takes this row (no second read).
        self._us_row_handoff_put(symbol, "SELL", order_no, matched)
        if not matched:
            return "not_listed"
        balance = self._us_cancel_balance_probe(state, symbol, "SELL", order_no, matched)
        decision = {}

        def apply(live):
            outcome = self._apply_us_pending_evidence(live, symbol, "SELL", order_no, matched, balance=balance)
            decision["outcome"] = outcome
            if outcome != "open":
                return  # filled or cancelled: settled and released, nothing to cancel
            broker_limit = self._safe_float(matched.get("order_price", 0), 0)
            if broker_limit > 0 and quote >= broker_limit:
                live.pop("pending_sell_below_limit_since", None)
                decision["outcome"] = "marketable"
                return
            order_qty = (self._safe_int(matched.get("order_qty", matched.get("ord_qty", 0)), 0)
                         or self._safe_int(live.get("pending_sell_qty", 0), 0))
            remaining = max(0, order_qty - self._safe_int(matched.get("filled_qty", 0), 0))
            if remaining <= 0:
                return
            first = not self._same_order_no(live.get("pending_sell_cancel_requested_order"), order_no)
            attempts = 1 if first else self._safe_int(live.get("pending_sell_cancel_attempts", 0), 0) + 1
            live["pending_sell_cancel_requested_order"] = order_no
            live["pending_sell_cancel_requested_at"] = self._timestamp()
            live["pending_sell_cancel_attempts"] = attempts
            live["pending_sell_cancel_error"] = ""
            if first:
                used = self._safe_int(live.get("us_exit_replace_count", 0), 0) if live.get("us_exit_replace_day") == day else 0
                live["us_exit_replace_day"] = day
                live["us_exit_replace_count"] = used + 1
                live["us_exit_replace_last_at"] = self._timestamp()
                # Read by the replacement sell (_us_exit_replace_basis): it
                # goes one step deeper and stays in the same exit.
                live["us_exit_replace_order"] = order_no
                live["us_exit_replace_quote"] = round(quote, 4)
                live["us_exit_replace_at"] = self._timestamp()
                live["us_exit_replace_step"] = self._safe_int(live.get("pending_sell_exit_step", 0), 0) + 1
                live["us_exit_replace_started"] = str(live.get("pending_sell_exit_started_at")
                                                      or live.get("pending_sell_placed_at") or "")
                # A signal-button exit is replaced at 1% again, never deeper.
                live["us_exit_replace_shallow"] = live.get("pending_sell_auto_exit") is False
                if used + 1 == self._US_EXIT_REPLACE_ALERT_PER_DAY and live.get("us_exit_replace_count_alerted") != day:
                    live["us_exit_replace_count_alerted"] = day
                    decision["count_alert"] = used + 1
            decision.update(outcome="cancel", remaining=remaining, attempts=attempts)

        if not self._us_exit_replace_save(key, order_no, apply):
            return "changed"
        if decision.get("outcome") == "confirming":
            return "cancel_confirming"
        if decision.get("outcome") != "cancel":
            return decision.get("outcome", "open")
        # cancel_overseas_order never retries an ambiguous answer itself, and
        # neither does this check: a repeat request (at most
        # _US_EXIT_CANCEL_MAX_ATTEMPTS, 30-90 s apart) goes out only after a
        # new history read above still lists the order open at the broker.
        error = ""
        broker = self._broker()
        try:
            with broker.request_options(timeout=8, retries=0):
                broker.cancel_overseas_order(order_no, symbol, decision["remaining"], exchange=self._us_exchange(symbol))
        except Exception as exc:
            # A timeout can hide an accepted cancel: the order stays pending
            # and only a later broker row releases it.
            error = str(exc)[:160] or type(exc).__name__

        def record(live):
            if self._same_order_no(live.get("pending_sell_cancel_requested_order"), order_no):
                live["pending_sell_cancel_error"] = error

        self._us_exit_replace_save(key, order_no, record)
        if decision.get("count_alert"):
            # A sign of a runaway or a stock in free fall: tell the owner once
            # a session, keep chasing (the stop-loss must not stop).
            self._notify_owner(f"{symbol} 오늘 청산 주문 취소·재주문이 {decision['count_alert']}회에 이르렀습니다. "
                               "한도 없이 계속 더 낮은 지정가로 다시 내고 있으니 시세와 증권사 주문 내역을 확인해 주세요.")
        kind = str(state.get("pending_sell_type", "") or "SELL")
        head = (f"{symbol} {kind} 주문 {order_no}: 시세 ${quote:g}가 {int(below_for)}초째 지정가 ${limit:g}보다 낮아 "
                f"남은 {decision['remaining']}주 취소를 요청했습니다 ({decision['attempts']}/{self._US_EXIT_CANCEL_MAX_ATTEMPTS})")
        if error:
            self._append_runtime_log("warning", f"{head} — 취소 요청 실패: {error}. 주문은 그대로 대기하고 다시 확인합니다.",
                                     symbol=symbol, market="US", dedup_sec=60)
            return "cancel_failed"
        next_step = self._safe_int(state.get("pending_sell_exit_step", 0), 0) + 1
        self._append_runtime_log("warning", f"{head}. 브로커가 취소를 확인한 뒤에만 남은 수량을 현재가 "
                                            f"-{self._us_exit_buffer_for(state, next_step):g}% 지정가로 다시 냅니다.",
                                 symbol=symbol, market="US", dedup_sec=60)
        return "cancel_requested"

    def _log_us_exit_cancel_outcome(self, state, symbol, order_no, status, filled_qty):
        """The broker settled an exit we asked to cancel (called before release)."""
        left = self._safe_int(state.get("position_qty", 0), 0)
        if left <= 0:
            for key in self._US_EXIT_REPLACE_MARKER_KEYS:
                state.pop(key, None)
        # When the rest was freed: only a sell soon after continues this exit
        # (_us_exit_replace_basis). Not a us_exit_replace_* key, which a
        # signal pass's store takes from the stored copy.
        state["us_exit_released_at"] = self._timestamp()
        tail =(f" — 남은 {left}주는 다음 청산 감시에서 현재가로 다시 냅니다" if left > 0
                else " — 남은 수량이 없어 다시 내지 않습니다")
        try:
            self._append_runtime_log("info", f"{symbol} 청산 주문 {order_no} 브로커 확인: {status} · 체결 {filled_qty}주{tail}",
                                     symbol=symbol, market="US", dedup_sec=60)
        except Exception:
            pass

    _US_CANCEL_CONFIRM_SEC = 15   # second look at a cancelled exit before its rest goes out again

    def _us_cancel_remaining(self, state, side, order_no, matched):
        """Shares to send again when `matched` is the end row (CANCELLED, or
        FILLED short of the order) of an exit the exit watch asked to cancel;
        else 0."""
        state = state or {}
        if side != "SELL" or not matched or \
                not self._same_order_no(state.get("pending_sell_cancel_requested_order"), order_no):
            return 0
        if str(matched.get("status", "")).upper() not in ("FILLED", "CANCELLED"):
            return 0
        order_qty = (self._safe_int(matched.get("order_qty", matched.get("ord_qty", 0)), 0)
                     or self._safe_int(state.get("pending_sell_qty", 0), 0))
        return max(0, order_qty - self._safe_int(matched.get("filled_qty", 0), 0))

    def _us_cancel_second_look_due(self, state, matched):
        seen_at = (state or {}).get("pending_sell_cancel_seen_at")
        if not seen_at or self._safe_int(state.get("pending_sell_cancel_seen_filled", -1), -1) != \
                self._safe_int(matched.get("filled_qty", 0), 0):
            return False
        since = self._seconds_since(seen_at)
        return since is not None and since >= self._US_CANCEL_CONFIRM_SEC

    def _us_cancel_balance_probe(self, state, symbol, side, order_no, matched):
        """{"qty": shares held now} read outside the state lock when `matched`
        is the second look at a cancelled exit ("qty" None: the read failed);
        None when no read is due."""
        if not self._us_cancel_remaining(state, side, order_no, matched) or \
                not self._us_cancel_second_look_due(state, matched):
            return None
        return {"qty": self._us_fresh_held_qty(symbol)}

    def _us_fresh_held_qty(self, symbol):
        """Shares of `symbol` in a broker balance read now, past the PAPER read
        cache (request_options fresh=True), or None if the read fails."""
        broker = self._broker()
        try:
            with broker.request_options(timeout=5, retries=0, fresh=True):
                balance = broker.get_balance(exchange=self._us_exchange(symbol))
        except Exception:
            return None
        rows = balance.get("holdings") if isinstance(balance, dict) else None
        if not isinstance(rows, list):
            return None
        wanted = str(symbol or "").strip().upper()
        for row in rows:
            if str((row or {}).get("symbol", "")).strip().upper() == wanted:
                return max(0, self._safe_int(row.get("qty", 0), 0))
        return 0

    def _us_cancel_release_gate(self, state, symbol, order_no, matched, remaining, balance):
        """True once a cancelled exit may be released and its rest sent again.

        12-05 review: one CANCELLED row is not enough. The row must read the
        same at least 15 s later (no fill, or the same cumulative fill), and a
        balance read then must still hold the shares to send again. Until
        then the order stays pending, so nothing else goes out for the symbol;
        an order never confirmed ends by its expiry."""
        filled = self._safe_int(matched.get("filled_qty", 0), 0)
        seen_at = state.get("pending_sell_cancel_seen_at")
        seen_filled = self._safe_int(state.get("pending_sell_cancel_seen_filled", -1), -1)
        if not seen_at or seen_filled != filled or self._seconds_since(seen_at) is None:
            state["pending_sell_cancel_seen_at"] = self._timestamp()
            state["pending_sell_cancel_seen_filled"] = filled
            changed = f" (체결 {seen_filled}주 → {filled}주로 바뀜)" if seen_at else ""
            self._log_us_exit_gate(
                "info", symbol,
                f"{symbol} 청산 주문 {order_no}: 브로커 {str(matched.get('status', '')).upper()} · 체결 {filled}주{changed}. "
                f"{self._US_CANCEL_CONFIRM_SEC}초 뒤 다시 조회해 같은 결과와 잔고를 확인한 뒤 남은 {remaining}주를 다시 냅니다.")
            return False
        if self._seconds_since(seen_at) < self._US_CANCEL_CONFIRM_SEC or balance is None:
            return False  # not due yet, or this caller did not read the balance
        held = balance.get("qty")
        if held is None:
            self._log_us_exit_gate("warning", symbol,
                                   f"{symbol} 청산 주문 {order_no}: 취소를 두 번 확인했지만 잔고 조회에 실패해 재주문을 보류합니다. "
                                   "다음 확인에서 다시 봅니다.")
            self._us_exit_hold(state, symbol, order_no, f"취소 재확인 뒤 잔고 조회 실패 · 남은 {remaining}주 재주문 보류")
            return False
        if held < remaining:
            self._log_us_exit_gate("warning", symbol,
                                   f"{symbol} 청산 주문 {order_no}: 취소를 두 번 확인했지만 브로커 잔고 {held}주가 "
                                   f"남은 {remaining}주보다 적어 재주문하지 않고 대기합니다.")
            self._us_exit_hold(state, symbol, order_no,
                               f"취소 재확인 뒤 브로커 잔고 {held}주가 남은 {remaining}주보다 적음 · 재주문 보류")
            return False
        return True

    # 12-05 re-review: while one of these holds lasts the session's stop-loss
    # cannot go out, and a runtime-log warning alone went unseen.
    _US_EXIT_HOLD_KEYS = ("pending_sell_exit_hold_order", "pending_sell_exit_hold_reason",
                          "pending_sell_exit_hold_at", "pending_sell_exit_hold_alerted")

    def _us_exit_hold(self, state, symbol, order_no, reason):
        """Record why this exit is held (the HOLD reason shows it) and alert
        the owner once per order. Cleared with the order (_clear_pending_sell)."""
        if not (state.get("pending_sell_exit_hold_reason") == reason
                and self._same_order_no(state.get("pending_sell_exit_hold_order"), order_no)):
            state["pending_sell_exit_hold_order"] = order_no
            state["pending_sell_exit_hold_reason"] = reason
            state["pending_sell_exit_hold_at"] = self._timestamp()
        if not self._same_order_no(state.get("pending_sell_exit_hold_alerted"), order_no):
            state["pending_sell_exit_hold_alerted"] = order_no  # one attempt per order, sent or not
            self._notify_owner(f"{symbol} 청산 보류 · 주문 {order_no}: {reason}. 증권사 주문 내역을 확인해 주세요.")

    def _us_exit_hold_save(self, key, state, symbol, order_no, reason):
        """_us_exit_hold on the stored state; skipped when it would change
        nothing (the check sees the same hold every pass)."""
        if state.get("pending_sell_exit_hold_reason") == reason \
                and self._same_order_no(state.get("pending_sell_exit_hold_order"), order_no) \
                and self._same_order_no(state.get("pending_sell_exit_hold_alerted"), order_no):
            return
        self._us_exit_replace_save(key, order_no, lambda live: self._us_exit_hold(live, symbol, order_no, reason))

    def _us_exit_shallow(self, state):
        """Whether this exit goes out at the 1% limit instead of the deep
        steps: a sell of the screen's signal button (and its replacements),
        or a symbol whose deep limit the broker refused on price today."""
        state = state or {}
        if state.get("pending_sell_order_no") and state.get("pending_sell_auto_exit") is False:
            return True
        return state.get("us_exit_price_reject_day") == self._us_session_date(self._now().replace(tzinfo=None))

    def _us_exit_buffer_for(self, state, step):
        return 1.0 if self._us_exit_shallow(state) else self._us_exit_buffer_pct(step)

    def _us_exit_unfilled_alert_sec(self):
        minutes = self._safe_float(self._config("daytrade_us_exit_unfilled_alert_min", str(self._US_EXIT_UNFILLED_ALERT_MIN)),
                                   self._US_EXIT_UNFILLED_ALERT_MIN)
        return min(max(minutes, 1.0), 60.0) * 60

    def _us_exit_unfilled_alert(self, key, state, symbol, order_no):
        """Alert the owner once per exit (the first order and its
        replacements) unfilled this long in today's regular session. Called
        from the exit watch's check in the regular session only; time before
        09:30 ET (a pre-market exit) does not count. Never sells or cancels."""
        started = str(state.get("pending_sell_exit_started_at") or state.get("pending_sell_placed_at") or "")
        if not started or str(state.get("us_exit_replace_alerted_for", "") or "") == started:
            return False
        since = self._seconds_since(started)
        if since is None:
            return False
        et = self._us_et_now()
        since_open = (et - et.replace(hour=9, minute=30, second=0, microsecond=0)).total_seconds()
        unfilled = min(since, since_open)
        if unfilled < self._us_exit_unfilled_alert_sec():
            return False
        if not self._us_exit_replace_save(key, order_no, lambda live: live.update(us_exit_replace_alerted_for=started)):
            return False
        step = self._safe_int(state.get("pending_sell_exit_step", 0), 0)
        limit = self._us_exit_pending_limit(state)
        qty = self._safe_int(state.get("pending_sell_qty", 0), 0)
        message = (f"{symbol} {state.get('pending_sell_type', 'SELL')} 청산이 {int(unfilled // 60)}분째 체결되지 않았습니다 · "
                   f"주문 {order_no} {qty}주 · 지정가 ${limit:g} (현재가 -{self._us_exit_buffer_for(state, step):g}%, 재주문 {step}회). "
                   "시세보다 높으면 계속 취소 후 새 시세 기준으로 다시 냅니다. 거래정지·호가 공백인지 증권사 화면을 확인해 주세요.")
        self._log_us_exit_gate("warning", symbol, message)
        self._notify_owner(message)
        return True

    def _notify_owner(self, text, market="US"):
        """Best effort, never raises: the Discord webhook the owner already set
        for coin and trade-verification alerts (struct.coin_alert_settings),
        through the shared notifier queue. Nothing without a webhook or a
        session owner. No new integration."""
        try:
            struct = self.struct
            owner = str(struct._current_user_id() or "").strip()
            if not owner:
                return False
            webhook = str((struct.coin_alert_settings(owner) or {}).get("webhook", "") or "")
            if not webhook:
                return False
            lane = "미장 단타" if self._is_us_market(market) else "국장 단타"
            prefix = f"[stock8 {lane}·모의]" if _PAPER_MODE else f"[stock8 {lane}]"
            return bool(struct.model("notifier").shared().discord(webhook, f"{prefix} {text}"))
        except Exception:
            return False

    def _log_us_exit_gate(self, level, symbol, message):
        try:
            self._append_runtime_log(level, message, symbol=symbol, market="US", dedup_sec=60)
        except Exception:
            pass

    def _us_exit_replace_basis(self, state, symbol, current_price):
        """{"basis", "replaces", "step", "started"} for an automatic US sell.

        Every automatic exit is priced from the lower of the signal price and
        a fresh KIS last price. The exit watch's signal price is the
        balance's evaluation price, which on 12-04 stood above the market
        (the 05:41 order). A failed quote falls back to the signal price (or,
        for a replacement, the quote the cancel saw): the exit still goes out.

        A sell continues an exit cancelled above the market (next, deeper
        step; same start for the unfilled alert) only when it goes out within
        _US_EXIT_CHAIN_SEC of that order's release; a later sell is a new
        exit signal and starts over (12-07 review).

        Floor (12-07 review): a quote under 90% of the reference is suspect
        (get_current_price falls back to another exchange's last price), so
        the basis goes no lower than 90% of the reference. The quote is not
        dropped (re-review): in a fall the signal price (the balance's
        evaluation) stands above the market, and an order at it rests above
        the market for a whole replace cycle. The reference is the signal
        price for a first order and, for a replacement, the quote the cancel
        saw: that one already stayed under the previous limit for 10 s of
        fresh reads, so a real fall is followed at most ~10% per round."""
        price = self._safe_float(current_price, 0)
        state = state if state is not None else {}
        replaced = str(state.get("us_exit_replace_order", "") or "")
        if replaced:
            released = state.get("us_exit_released_at")
            if released:
                since = self._seconds_since(released)
                fresh = since is not None and 0 <= since <= self._US_EXIT_CHAIN_SEC
            else:  # a cancel recorded before the release stamp existed
                age = self._seconds_since(state.get("us_exit_replace_at"))
                fresh = age is not None and age <= self._US_EXIT_REPLACE_BASIS_TTL_SEC
            if not fresh:
                for key in self._US_EXIT_REPLACE_MARKER_KEYS:
                    state.pop(key, None)
                replaced = ""
        cancel_quote = self._safe_float(state.get("us_exit_replace_quote", 0), 0) if replaced else 0.0
        reference = cancel_quote if replaced and cancel_quote > 0 else price
        quote = self._us_fresh_quote(symbol)
        if quote > 0 and reference > 0 and quote < reference * self._US_EXIT_QUOTE_FLOOR:
            floor = reference * self._US_EXIT_QUOTE_FLOOR
            self._log_us_exit_gate(
                "warning", symbol,
                f"{symbol} 청산 기준가: 새 시세 ${quote:g}가 {'취소 시점 시세' if replaced else '판단가'} ${reference:g}의 "
                f"{int(self._US_EXIT_QUOTE_FLOOR * 100)}% 아래라 다른 거래소의 오래된 체결가일 수 있어 하한 ${floor:.4g}를 기준으로 냅니다.")
            quote = floor
        if not quote and replaced:
            quote = cancel_quote
        candidates = [value for value in (price, quote) if value > 0]
        plan = {"basis": min(candidates) if candidates else price, "replaces": replaced, "step": 0, "started": "",
                "shallow": False}
        if replaced:
            plan["step"] = max(1, self._safe_int(state.get("us_exit_replace_step", 1), 1))
            plan["started"] = str(state.get("us_exit_replace_started", "") or "")
            plan["shallow"] = bool(state.get("us_exit_replace_shallow"))
        return plan

    # -- US close guard (MOC) ---------------------------------------------
    # 10-17: PAPER bought four inverse ETFs on Friday afternoon and the PC
    # slept, so the 15:40 ET flatten never ran. They were +$726 at Friday's
    # close and -$1,000 after Monday's open. While a US day-trade position is
    # held, a market-on-close sell for the same quantity rests at the broker;
    # an app exit cancels it first and sells only after the cancel is seen.
    # KIS 모의투자 accepts only limit orders, so this is LIVE-only by config.
    _US_MOC_LAST_PLACE_HHMM = "15:30"  # ET; exchanges stop taking MOC near 15:50

    def _us_moc_enabled(self):
        value = str(self._config("daytrade_us_moc_guard_enabled", "false") or "false").strip().lower()
        return value in ("1", "true", "yes", "on")

    def _us_moc_last_place_hhmm(self):
        # 30 minutes before the close: 12:30 ET on a 13:00 early close (MOC
        # entry stops at 12:50 there).
        return self._shift_hhmm(self._US_MOC_LAST_PLACE_HHMM, -self._us_close_shift_minutes())

    def _us_moc_window_open(self):
        return self._us_market_open() and self._regime_trend_clock("US")[1] < self._us_moc_last_place_hhmm()

    def _clear_us_moc(self, state):
        for key in ("moc_order_no", "moc_qty", "moc_placed_at", "moc_cancel_requested_at", "moc_cancel_error",
                    "moc_entry_avg"):
            state.pop(key, None)

    _MOC_SYNC_KEYS = ("position_qty", "avg_price", "orders", "last_exit_price", "last_exit_watch_at",
                      "last_exit_reason", "last_exit_action", "last_exit_order_no", "flat_after_exit_at",
                      "position_flat_at", "regime_reversal_exit_at", "realized_profit", "daily_realized_profit", "daily_realized_date",
                      "buy1_used", "buy2_used", "first_buy_date", "carried_overnight")

    def _us_moc_reconcile(self, state, symbol):
        """Book a filled or cancelled MOC through the pending-sell sync.

        Returns "none", "open", "filled" or "cancelled"."""
        order_no = str(state.get("moc_order_no", "") or "")
        if not order_no:
            return "none"
        if state.get("pending_sell_order_no"):
            return "open"  # an app sell is being confirmed; never mix the two
        moc_qty = self._safe_int(state.get("moc_qty", 0), 0)
        placed_at = str(state.get("moc_placed_at", "") or "")
        # Shares bought after the MOC was placed are not part of it: counting
        # from moc_qty alone would book the position as 0 and drop them.
        later_buys = {}
        for item in list(state.get("orders", []) or []):
            item = item or {}
            if placed_at and str(item.get("timestamp", "") or "") > placed_at                     and self._normalize_trade_action(item.get("action", "")) == "BUY":
                # One entry per order: a repeated record must not count twice.
                key = self._normalized_order_no(item.get("order_no")) or id(item)
                later_buys[key] = max(later_buys.get(key, 0), self._safe_int(item.get("filled_qty", 0), 0))
        later_bought = sum(later_buys.values())
        probe = dict(state)
        probe.update(pending_sell_order_no=order_no, pending_sell_placed_at=placed_at,
                     pending_sell_qty=moc_qty, pending_sell_type="SELL_MOC",
                     pending_sell_position_before=moc_qty + later_bought,
                     pending_sell_entry_avg=self._safe_float(state.get("moc_entry_avg", 0), 0)
                     or self._safe_float(state.get("avg_price", 0), 0))
        status = self._sync_us_pending_order(probe, symbol, "SELL", persist=False)
        if status in ("filled", "cancelled"):
            for key in self._MOC_SYNC_KEYS:
                if key in probe:
                    state[key] = probe[key]
            self._clear_us_moc(state)
        return status

    def _us_moc_release(self, state, symbol):
        """Before an app sell: True once no MOC holds the shares.

        Requests the cancel and checks the broker twice; otherwise the next
        pass sells (seconds later) after the cancel is observed. A failed
        cancel never frees the shares for a second sell."""
        if not state.get("moc_order_no"):
            return True
        if self._us_moc_reconcile(state, symbol) != "open":
            return not state.get("moc_order_no") and self._safe_int(state.get("position_qty", 0), 0) > 0
        if not state.get("moc_cancel_requested_at") or state.get("moc_cancel_error"):
            state["moc_cancel_requested_at"] = self._timestamp()
            try:
                self._broker().cancel_overseas_order(state["moc_order_no"], symbol, self._safe_int(state.get("moc_qty", 0), 0),
                                                     exchange=self._us_exchange(symbol))
                state["moc_cancel_error"] = ""
            except Exception as exc:
                state["moc_cancel_error"] = str(exc)[:160] or type(exc).__name__
                return False
        for _ in range(2):
            _clock.sleep(1.0)
            if self._us_moc_reconcile(state, symbol) != "open":
                return not state.get("moc_order_no") and self._safe_int(state.get("position_qty", 0), 0) > 0
        return False

    def _us_moc_reconcile_all(self):
        """Book every resting MOC, held or not, even when the app woke up after
        the close: the balance sync may already have zeroed a position its MOC
        sold, and a later reconcile must never touch a newer position."""
        for key, moc_state in list((self._load_state_map() or {}).items()):
            if not str(key).endswith(".US") or not (moc_state or {}).get("moc_order_no"):
                continue
            symbol = str(key)[:-3]
            if self._us_moc_reconcile(moc_state, symbol) != "open":
                self._store_state(moc_state)

    def _us_moc_guard(self, state, symbol):
        """Keep one MOC sell matching the held quantity; returns what it did."""
        if not self._us_moc_enabled():
            return "off"
        status = self._us_moc_reconcile(state, symbol)
        if status in ("filled", "cancelled"):
            return "moc_" + status
        qty = self._safe_int(state.get("position_qty", 0), 0)
        if state.get("moc_order_no"):
            if qty == self._safe_int(state.get("moc_qty", 0), 0) or not self._us_moc_window_open():
                return "kept"
            # The position changed (a scale-in): cancel; the next pass re-places.
            self._us_moc_release(state, symbol)
            return "resizing"
        if (qty <= 0 or state.get("pending_sell_order_no") or state.get("pending_buy_order_no")
                or not self._us_moc_window_open()):
            return "idle"
        try:
            order = self._submit_order(self._broker().sell_order, symbol, qty, price=0, order_type="MOC",
                                       exchange=self._us_exchange(symbol), market="US", side="SELL")
        except self.OrderBackoff:
            return "error"
        except Exception as exc:
            if self._order_rejection_kind(exc) == "account":
                self._record_account_halt(str(exc), "US")
            self._append_runtime_log("warning", f"{symbol} 장마감 보호(MOC) 주문 실패: {exc}", symbol=symbol, market="US", dedup_sec=600)
            return "error"
        state["moc_order_no"] = str((order or {}).get("order_no", "") or "")
        state["moc_qty"] = qty
        state["moc_placed_at"] = self._timestamp()
        state["moc_entry_avg"] = round(self._safe_float(state.get("avg_price", 0), 0), 4)
        self._append_order(state, "SELL_MOC", qty, self._safe_float(state.get("last_price", 0), 0), order or {},
                           strategy_id=state.get("strategy_id", "vrev"), reason="장마감 보호 MOC 매도 (PC 절전 대비)", status="OPEN")
        self._append_runtime_log("info", f"{symbol} 장마감 보호 MOC 매도 {qty}주 접수", symbol=symbol, market="US", dedup_sec=60)
        return "placed"

    def _default_state(self, symbol, market, seed, name="", strategy_id="vrev"):
        return {
            "symbol": symbol,
            "market": market,
            "name": name or self.strategy.symbol_name(symbol),
            "strategy_id": self.strategy._normalize_strategy(strategy_id),
            "seed": float(seed),
            "session_date": "",
            "first_buy_date": "",
            "buy1_used": False,
            "buy2_used": False,
            "position_qty": 0,
            "avg_price": 0.0,
            "realized_profit": 0.0,
            "manual_sell_enabled": False,
            "manual_sell_target_price": 0.0,
            "stop_loss_enabled": False,
            "stop_loss_price": 0.0,
            "halt_reason": "",
            "recent_errors": [],
            "orders": [],
            "last_signal": "HOLD",
            "last_exit_watch_at": "",
            "last_exit_action": "",
            "last_exit_reason": "",
            "last_exit_order_no": "",
            "last_manual_exit_at": "",
            "last_exit_price": 0.0,
            "carried_overnight": False,
            "updated_at": "",
            # 사전 예약 매도 주문 (잭팟가 근처 진입 시 지정가 선주문)
            "pending_sell_order_no": "",
            "pending_sell_price": 0,
            "pending_sell_qty": 0,
            "pending_sell_type": "",
            "pending_sell_placed_at": "",
            "broker_unmanaged_position": False,
            "broker_unmanaged_qty": 0,
        }

    def _session_carry_pending(self, state, market):
        """Pending-order fields a US session change keeps (LIVE and PAPER).

        12-04 PAPER SMX: the new US session (23:30 KST) reset the state to
        _default_state, which blanked pending_sell_* without any broker answer.
        Order 0000040374 (05:41 SELL_FULL) vanished from tracking, its order
        row stayed PENDING for good (reconciliation finds US orders only
        through these fields) and a second sell could go out meanwhile.

        A carried order ends only on a broker row or its expiry (20:30 ET after
        placement, or 18 h; EXPIRED_UNVERIFIED, logged): followed by the exit
        watch (_sync_unwatched_us_pending, LIVE and PAPER) and, in PAPER, by
        reconcile_order_history too. Domestic sessions keep their reset: a KS
        pending order has no expiry of that kind, so carrying one whose row the
        broker never lists would hold the stop-loss for good."""
        if not self._is_us_market(market):
            return {}
        return {key: value for key, value in (state or {}).items()
                if str(key).startswith(("pending_sell_", "pending_buy_"))}

    def _state_for(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev"):
        state_map = self._load_state_map()
        key = self._state_key(symbol, market)
        state = state_map.get(key, self._default_state(symbol, market, seed, name=name, strategy_id=strategy_id))
        state["symbol"] = symbol
        state["market"] = market
        state["seed"] = float(seed)
        state["strategy_id"] = self.strategy._normalize_strategy(strategy_id)
        if not state.get("name"):
            state["name"] = name or self.strategy.symbol_name(symbol)
        return state

    def _sync_broker_positions(self, market_filter=None):
        adopt_broker_positions = str(self._config("daytrade_adopt_broker_positions", "true") or "true").lower() == "true"
        market_filter = str(market_filter or "").upper().strip()
        domestic_holdings = []
        overseas_holdings = []
        fetched_markets = set()
        if market_filter != "US":
            try:
                raw = self._fetch_kis_balance_raw()
                # _fetch_kis_balance_raw swallows a failed balance call and
                # returns holdings=[]. Treating that as the broker's answer
                # zeroed every KS position below (dropped from the exit watch,
                # BUY1 re-opened). Only a real answer may clean up local state.
                if raw.get("holdings_ok", True) is not False:
                    domestic_holdings = raw.get("holdings", []) or []
                    fetched_markets.update(["KS", "KQ"])
            except Exception:
                domestic_holdings = []

        if market_filter in ("", "US"):
            try:
                overseas_holdings = self._broker().get_balance().get("holdings", []) or []
                fetched_markets.add("US")
            except Exception:
                overseas_holdings = []

        if len(fetched_markets) == 0:
            return

        holdings = []
        for item in domestic_holdings:
            row = dict(item or {})
            row["market"] = str(row.get("market", "KS") or "KS").upper()
            holdings.append(row)
        for item in overseas_holdings:
            row = dict(item or {})
            row["market"] = "US"
            holdings.append(row)

        state_map = self._load_state_map()
        if _state_unread(state_map):
            # 12-05 review R3: an unreadable ledger is not an empty one. Read
            # as empty, every holding would lack engine evidence and be shown
            # as the user's own (LIVE), or be adopted afresh (PAPER).
            try:
                self._append_runtime_log("warning", "단타 장부를 읽지 못해 이번 잔고 동기화를 건너뜁니다 (장부 변경 없음).",
                                         dedup_sec=600)
            except Exception:
                pass
            self._alert_unread_ledger_once()
            return
        _UNREAD_LEDGER_ALERTS.pop(self._unread_ledger_alert_key(), None)
        # What this sync changes is stored onto a fresh read under the state
        # lock (_save_broker_sync); top-level fields only, so a shallow copy.
        before_map = {key: dict(value) for key, value in state_map.items() if isinstance(value, dict)}
        changed = False
        default_strategy = self.strategy.defaults().get("strategy", "vrev")
        reserved_symbols = self._infinite_buy_symbols() if "US" in fetched_markets else set()
        # KS vrev exits on a US holding produced PRE_SELL_JACKPOT orders sent to
        # the domestic order API ("매매불가 종목").
        try:
            us_default_strategy = self.strategy.us_defaults().get("strategy", "us_premarket")
        except Exception:
            us_default_strategy = "us_premarket"

        # Read once, only when a PAPER balance without engine evidence needs it.
        permissions = None
        # (symbol, market, prev managed qty, balance qty, alert, last exit):
        # every new mark of the user's own shares, logged after the save
        # (12-05 review R1).
        marked = []

        # 브로커에 있는 종목 키셋 (qty > 0)
        broker_keys = set()
        for item in holdings:
            symbol = str(item.get("symbol", "") or "").strip()
            qty = self._safe_int(item.get("qty", 0), 0)
            if symbol == "" or qty <= 0:
                continue
            market = str(item.get("market", "KS") or "KS").upper()
            if market == "US" and symbol.upper() in reserved_symbols:
                # Infinite-buy shares: leaving them out of broker_keys also
                # clears any day-trade state that adopted them earlier.
                continue
            key = self._state_key(symbol, market)
            broker_keys.add(key)
            adopt_strategy = us_default_strategy if market == "US" else default_strategy

            state = state_map.get(key, self._default_state(symbol, market, 0, name=item.get("name", ""), strategy_id=adopt_strategy))
            prev_qty = self._safe_int(state.get("position_qty", 0), 0)
            prev_avg = self._safe_float(state.get("avg_price", 0), 0)
            broker_avg = self._safe_float(item.get("avg_price", 0), 0)
            purchase_amount = self._safe_float(item.get("purchase_amount", 0), 0)
            if qty > 0 and purchase_amount > 0:
                broker_avg = purchase_amount / qty
            rebuilt = self._state_order_open_position(state)
            rebuilt_qty = self._safe_int(rebuilt.get("qty", 0), 0)
            rebuilt_avg = self._safe_float(rebuilt.get("avg_price", 0), 0)

            was_marked_qty = self._safe_int(state.get("broker_unmanaged_qty", 0), 0) \
                if state.get("broker_unmanaged_position") else 0
            state["symbol"] = symbol
            state["market"] = market
            state.pop("broker_absent_since", None)
            state.pop("broker_unmanaged_absent_since", None)
            state["name"] = item.get("name", state.get("name", "") or self.strategy.symbol_name(symbol))
            broker_last_price = self._safe_float(item.get("current_price", 0), 0)
            eval_amount = self._safe_float(item.get("eval_amount", 0), 0)
            if broker_last_price <= 0 and qty > 0 and eval_amount > 0:
                broker_last_price = eval_amount / qty
            if broker_last_price > 0:
                state["last_price"] = round(broker_last_price, 4)
            if not state.get("strategy_id"):
                state["strategy_id"] = adopt_strategy

            managed_qty = max(prev_qty, rebuilt_qty)
            managed_avg = rebuilt_avg if rebuilt_avg > 0 else prev_avg
            adopt_this = adopt_broker_positions
            if not self._is_us_market(market) and not self._engine_backs_holding(state):
                # 12-05 order-safety review: LIVE 000660 3 / 005930 13 were
                # adopted with no order of ours, then stayed managed for good
                # (prev_qty) with buy1_used set. Only the default lock kept
                # the stop-loss and the 15:10 close rule from selling them.
                # A domestic balance the engine has no order evidence for is
                # managed only where adoption is allowed; elsewhere it is
                # shown as the user's own (broker_unmanaged_*) and left out
                # of the exit watch, add-on buys, the seed and the daily loss.
                if permissions is None and _PAPER_MODE and adopt_broker_positions:
                    permissions = self._sync_lock_permissions()
                adopt_this = self._unbacked_adoption_allowed(symbol, market, adopt_broker_positions, permissions)
                if not adopt_this:
                    managed_qty = 0
            # Right after our own exit fill the balance can still list the sold
            # shares (holding-update lag, then a 120 s cache). Re-adopting them
            # made the exit watch re-send sells for shares that no longer
            # existed ("잔고내역이 없습니다") on every tick until the cache expired.
            # The grace keys on our own position, not on the order history:
            # 12-02 PAPER 114800 kept an unsold 11-13 BUY (the account was
            # rejected 11-16), so the rebuilt quantity stayed 1317, the grace
            # never applied and the flat-close sell went out three more times.
            recently_flat = prev_qty <= 0 and (
                _clock.time() - self._safe_float(state.get("flat_after_exit_at", 0), 0) < _READOPT_GRACE_SEC)
            if recently_flat:
                pass
            elif managed_qty > 0:
                # Once the broker balance is available it is authoritative.
                # Local order reconstruction may lag partial fills, corporate
                # actions or externally submitted orders and must not keep a
                # stale quantity/average price alive indefinitely.
                state["position_qty"] = qty
                authoritative_avg = broker_avg if broker_avg > 0 else managed_avg
                if authoritative_avg > 0:
                    state["avg_price"] = round(authoritative_avg, 4)
                state["broker_unmanaged_position"] = False
                state["broker_unmanaged_qty"] = 0
                state.pop("broker_unmanaged_alerted", None)
                if qty > 0:
                    state["buy1_used"] = True
            elif adopt_this:
                state["position_qty"] = qty
                if broker_avg > 0:
                    state["avg_price"] = round(broker_avg, 4)
                state["broker_unmanaged_position"] = False
                state["broker_unmanaged_qty"] = 0
                state.pop("broker_unmanaged_alerted", None)
            else:
                if prev_qty > 0:
                    # Managed until now without engine evidence (see above):
                    # the engine holds nothing of it, so no BUY stage is used.
                    state["buy1_used"] = False
                    state["buy2_used"] = False
                if not self._is_us_market(market) and qty > 0 and (prev_qty > 0 or was_marked_qty != qty):
                    # One owner alert per marking (cleared with the mark):
                    # an engine lot read as the user's own (lost ledger,
                    # remainder after a sell) would no longer be stopped out.
                    alert = not state.get("broker_unmanaged_alerted")
                    state["broker_unmanaged_alerted"] = True
                    marked.append((symbol, market, prev_qty, qty, alert, state.get("flat_after_exit_at")))
                state["position_qty"] = 0
                state["avg_price"] = 0.0
                state["broker_unmanaged_position"] = qty > 0
                state["broker_unmanaged_qty"] = qty
            state["updated_at"] = self._timestamp()
            state_map[key] = state
            changed = True

        # 로컬 state에 보유중으로 표시돼있지만 브로커에 없는 종목 → 수량 0으로 정리
        now_at = self._timestamp()
        absent_long_before = (self._now() - datetime.timedelta(seconds=_FLAT_HISTORY_LAG_SEC)).strftime("%Y-%m-%d %H:%M:%S")
        for key, state in state_map.items():
            local_qty = self._safe_int(state.get("position_qty", 0), 0)
            local_market = str(state.get("market", "KS") or "KS").upper()
            if local_market not in fetched_markets or key in broker_keys:
                continue
            if local_qty > 0:
                state["position_qty"] = 0
                state["avg_price"] = 0.0
                state["buy1_used"] = False
                state["buy2_used"] = False
                state["broker_unmanaged_position"] = False
                state["broker_unmanaged_qty"] = 0
                state["updated_at"] = self._timestamp()
                state_map[key] = state
                changed = True
            elif not self._is_us_market(local_market) and (
                    state.get("broker_unmanaged_position") or self._safe_int(state.get("broker_unmanaged_qty", 0), 0) > 0):
                # The user's own shares are gone from the balance: the
                # unmanaged mark (which holds back new buys) goes with them,
                # once successful reads have left the symbol out for
                # _FLAT_HISTORY_LAG_SEC in a row (12-05 review C3: one read
                # can miss a holding, and the mark is what refuses a buy).
                unmanaged_absent_since = str(state.get("broker_unmanaged_absent_since", "") or "")
                if not unmanaged_absent_since:
                    state["broker_unmanaged_absent_since"] = now_at
                    changed = True
                elif unmanaged_absent_since <= absent_long_before:
                    state["broker_unmanaged_position"] = False
                    state["broker_unmanaged_qty"] = 0
                    state.pop("broker_unmanaged_absent_since", None)
                    state.pop("broker_unmanaged_alerted", None)
                    state["updated_at"] = self._timestamp()
                    changed = True
            elif "broker_unmanaged_absent_since" in state:
                state.pop("broker_unmanaged_absent_since", None)
                changed = True
            # Without a sell row the zeroed lot stayed open in the order
            # history (PAPER 114800, EMBJ, QNT, AMD, BW, ASPN). It is closed
            # once successful reads have left the symbol out for
            # _FLAT_HISTORY_LAG_SEC in a row: one read can miss a holding (no
            # continuation query, a fill not shown yet), and a closed history
            # would leave that holding unmanaged with adoption off. A buy
            # still waiting for its fill is left to its own confirmation.
            # Domestic lots are counted as engine evidence (12-05 review R2):
            # an unconfirmed sell or a buy whose answer was lost keeps the
            # lot open until this closes it, so neither backs a later buy of
            # the user's.
            if self._is_us_market(local_market):
                lot_qty = self._safe_int(self._state_order_open_position(state).get("qty", 0), 0)
            else:
                lot_qty = self._engine_backed_qty(state)
            open_lot = not state.get("pending_buy_order_no") and lot_qty > 0
            absent_since = str(state.get("broker_absent_since", "") or "")
            if not open_lot:
                if "broker_absent_since" in state:
                    state.pop("broker_absent_since", None)
                    changed = True
            elif not absent_since:
                state["broker_absent_since"] = now_at
                changed = True
            elif absent_since <= absent_long_before:
                if absent_since > str(state.get("position_flat_at", "") or ""):
                    state["position_flat_at"] = absent_since
                state.pop("broker_absent_since", None)
                changed = True

        skipped = set()
        if changed and self._save_broker_sync(before_map, state_map, skipped=skipped) is False:
            return  # nothing was stored; the next sync marks and logs anew
        for symbol, market, prev_qty, qty, alert, flat_after_exit_at in marked:
            if self._state_key(symbol, market) in skipped:
                continue  # not stored: another writer moved the row on; the next sync judges it anew
            self._log_unmanaged_mark(symbol, market, prev_qty, qty, alert, flat_after_exit_at)

    def _unread_ledger_alert_key(self):
        try:
            return self._state_path()
        except Exception:
            return ""

    def _alert_unread_ledger_once(self):
        """One owner alert while the balance sync keeps finding the ledger
        unreadable (12-06 re-review): meanwhile the exit watch, which lists
        positions from the ledger, sees none of the engine's holdings. Not
        repeated until a sync reads the ledger again. Best effort."""
        key = self._unread_ledger_alert_key()
        with self._global_lock("unread_ledger_alert"):
            if key in _UNREAD_LEDGER_ALERTS:
                return False
            _UNREAD_LEDGER_ALERTS[key] = self._timestamp()
        self._notify_owner(
            "단타 장부(live_state.json)를 읽지 못해 잔고 동기화를 건너뛰고 있습니다. 장부를 읽을 수 있을 때까지 청산 감시는 "
            "엔진 보유를 보지 못해 자동 손절·장마감 정리가 동작하지 않습니다. 장부 파일을 확인해 주세요.", market="KS")
        return True

    def _log_unmanaged_mark(self, symbol, market, prev_qty, qty, alert, flat_after_exit_at=0):
        """Warn about a domestic balance newly shown as the user's own (no
        engine evidence): every new mark is logged, and the owner is alerted
        once per mark. An engine lot read this way (a lost ledger, a remainder
        after a sell) would no longer be stopped out, so it must be seen.
        Display only: the state is already stored, nothing is ordered."""
        if prev_qty > 0:
            message = (f"{symbol} 엔진 주문 근거가 없는 보유 {prev_qty:,}주를 단타 관리에서 제외했습니다 "
                       f"(개인 보유 {qty:,}주로 표시 · 자동 손절·장마감 정리·추가 매수·단타 시드 제외)")
        else:
            message = (f"{symbol} 엔진 주문 근거가 없는 잔고 {qty:,}주를 개인 보유로 표시했습니다 "
                       "(자동 손절·장마감 정리·추가 매수·단타 시드 제외 · 이 종목 신규 매수 안 함)")
        recent_exit = _clock.time() - self._safe_float(flat_after_exit_at, 0) < 3600
        if recent_exit:
            message += " · 직전 엔진 매도 뒤 잔고에 남은 수량이면 증권사 주문 내역에서 체결을 확인하세요"
        try:
            self._append_runtime_log("warning", message, symbol=symbol, market=market, dedup_sec=3600,
                                     meta={"symbol": symbol, "prev_position_qty": prev_qty, "broker_qty": qty,
                                           "broker_unmanaged": True})
        except Exception:
            pass
        if alert:
            self._notify_owner(
                f"{symbol} 엔진 주문 근거가 없는 보유 {qty:,}주를 개인 보유로 분류했습니다. 자동 손절·장마감 정리 대상이 아닙니다. "
                "엔진이 산 주식이라면 국내 단타 화면과 증권사 주문 내역을 확인해 주세요.", market=market)

    def _sync_lock_permissions(self):
        """The order policy for the balance sync: None when none is wired,
        False when the read failed (treated as locked: never adopt)."""
        policy = getattr(self.struct, "order_policy", None)
        if policy is None:
            return None
        try:
            return policy.read() or {}
        except Exception:
            return False

    def _save_broker_sync(self, before_map, after_map, skipped=None):
        """Store what the balance sync changed onto the state read again under
        the state lock, field by field (12-05 re-review). The sync computes on
        a map read without the lock; saving that map whole could undo a
        pending order, cancel bookkeeping or a fill stored meanwhile. A symbol
        another writer created or removed meanwhile is left to that writer;
        the next sync, seconds later, reads it again. So is a new mark of the
        user's own shares on a row that has engine evidence by now (12-06
        re-review: an engine buy of 10 stored between the sync's read and
        this save was zeroed and marked as the user's own, with an owner
        alert). `skipped` (a set) receives the keys whose sync view was not
        stored, so the caller logs no mark for them."""
        absent = self._US_ABSENT
        with self._global_lock("state_io"):
            current = self._load_state_map()
            if _state_unread(current):
                # Saving onto an unreadable ledger would replace it with the
                # symbols of this one balance read; the next sync retries.
                return False
            current = current or {}
            dirty = False
            for key, after in after_map.items():
                if not isinstance(after, dict):
                    continue
                before = before_map.get(key)
                if before is None:
                    if key not in current:
                        current[key] = after  # adopted by this sync
                        dirty = True
                    elif skipped is not None:
                        skipped.add(key)
                    continue
                live = current.get(key)
                if before == after or not isinstance(live, dict):
                    continue
                if self._new_unmanaged_mark(before, after) and self._engine_backs_holding(live) \
                        and not self._engine_backs_holding(before):
                    # Evidence the sync did not see (it read `before`).
                    if skipped is not None:
                        skipped.add(key)
                    continue
                for name in set(before) | set(after):
                    if name not in after:
                        if name in live:
                            live.pop(name, None)
                            dirty = True
                    elif before.get(name, absent) != after[name] and live.get(name, absent) != after[name]:
                        live[name] = after[name]
                        dirty = True
            if dirty:
                self._save_state_map(current)
            return True

    def _new_unmanaged_mark(self, before, after):
        """Whether the balance sync newly marks a domestic row as the user's
        own (or changes the marked quantity): the change that zeroes the
        managed position and drops it from the exit watch."""
        if self._is_us_market((after or {}).get("market", (before or {}).get("market", "KS"))):
            return False
        if not (after or {}).get("broker_unmanaged_position"):
            return False
        before = before or {}
        return (not before.get("broker_unmanaged_position")
                or self._safe_int(before.get("broker_unmanaged_qty", 0), 0)
                != self._safe_int(after.get("broker_unmanaged_qty", 0), 0))

    def _store_state(self, state):
        with self._global_lock("state_io"):
            state_map = self._load_state_map()
            key = self._state_key(state.get("symbol", ""), state.get("market", "KS"))
            state_map[key] = state
            self._save_state_map(state_map)

    def _us_order_marks(self, state):
        """The US order numbers a signal pass saw stored (_store_signal_state)."""
        state = state or {}
        return {name: self._normalized_order_no(state.get(name + "_order_no"))
                for name in ("pending_buy", "pending_sell", "moc")}

    def _store_signal_state(self, state, marks=None):
        """Store a signal pass's state without undoing order work done meanwhile.

        A signal pass (screen poll, entry cycle) reads the state, spends
        seconds on quotes and bars, then stored the dict whole. Meanwhile the
        exit watch, holding the symbol's order lock, may have released the
        order this pass read and sent a replacement, or recorded cancel
        attempts, and the whole-dict store erased them (12-05 review). `marks`
        are the US order numbers this pass last saw stored. If the stored
        state now holds others, another pass moved an order on: its write
        stands and this pass's view is dropped (the next pass recomputes it).
        For the same open order the stored per-order fields win, and the
        exit watch's us_exit_replace_* bookkeeping is always the stored one.
        Returns whether it stored."""
        if marks is None or not self._is_us_market(state.get("market", "KS")):
            self._store_state(state)
            return True
        key = self._state_key(state.get("symbol", ""), state.get("market", "US"))
        with self._global_lock("state_io"):
            state_map = self._state_map_for_update()
            live = state_map.get(key)
            if isinstance(live, dict):
                if self._us_order_marks(live) != marks:
                    return False
                for name, order_no in marks.items():
                    prefix = name + "_"
                    if order_no and self._normalized_order_no(state.get(prefix + "order_no")) == order_no:
                        for field in [k for k in state if str(k).startswith(prefix)]:
                            state.pop(field, None)
                        state.update({k: copy.deepcopy(v) for k, v in live.items() if str(k).startswith(prefix)})
                for field in [k for k in state if str(k).startswith("us_exit_replace_")]:
                    state.pop(field, None)
                state.update({k: copy.deepcopy(v) for k, v in live.items() if str(k).startswith("us_exit_replace_")})
            state_map[key] = state
            self._save_state_map(state_map)
        return True

    def _profile_for(self, symbol, strategy_id="vrev", market="KS"):
        resolved_strategy = self.strategy._normalize_strategy(strategy_id)
        if resolved_strategy in ('paper_selective_breakout', 'paper_selective_pullback'):
            return {**self.strategy._default_profile_for_market(market=market),
                    'budget_ratio': .3, 'buy_split_ratio': 1.0, 'stop_loss_pct': 1.0,
                    'jackpot_take_profit_pct': 2.5, 'carry_overnight_enabled': False,
                    'stop_reentry_same_day_block': True}
        if resolved_strategy == 'paper_momentum_ride':
            return {**self.strategy._default_profile_for_market(market=market),
                    'budget_ratio': 1.0, 'buy_split_ratio': 1.0,
                    'stop_loss_pct': self._momentum_params(market)['stop_pct'],
                    'max_live_day_range_pct': 60.0, 'max_live_gap_pct': 60.0,
                    'carry_overnight_enabled': False, 'stop_reentry_same_day_block': False}
        if resolved_strategy == 'paper_regime_trend':
            return {**self.strategy._default_profile_for_market(market=market),
                    'budget_ratio': 1.0, 'buy_split_ratio': 1.0,
                    'stop_loss_pct': self._regime_trend_params(market)['stop_pct'],
                    'carry_overnight_enabled': False, 'stop_reentry_same_day_block': False}
        default_profile = self.strategy._default_profile_for_market(market=market, strategy_id=resolved_strategy)
        trained_profile = self.strategy.latest_profile(symbol=symbol, strategy_id=resolved_strategy, market=market)
        if isinstance(trained_profile, dict):
            return {**default_profile, **trained_profile}
        latest = self.strategy.latest_training(market=market) or {}
        latest_strategy = latest.get("strategy_id", latest.get("best", {}).get("summary", {}).get("strategy_id", "vrev"))
        if latest.get("symbol") == symbol and latest_strategy == resolved_strategy:
            return {**default_profile, **(latest.get("best", {}).get("profile", {}) or {})}
        return default_profile

    def _load_runtime_logs(self, market=""):
        with self._global_lock("runtime_log_io"):
            fs = self._fs()
            logs = []
            targets = []
            market_key = str(market or "").upper().strip()
            if market_key in ("US", "KS", "KQ", "KR"):
                targets.append(self._runtime_log_path(market=market_key))
            else:
                targets = [
                    self._runtime_log_path("KS"),
                    self._runtime_log_path("US"),
                    f"{self._data_root()}/runtime_logs.json",
                ]
            for path in targets:
                try:
                    if fs.exists(path) == False:
                        continue
                    chunk = fs.read.json(path, default=[]) or []
                    if isinstance(chunk, list):
                        logs.extend(chunk)
                except Exception:
                    continue
            if isinstance(logs, list) is False:
                return []
            return [self._normalize_display_log_item(item) for item in logs]

    def _append_runtime_log(self, level, message, symbol="", strategy_id="vrev", meta=None, dedup_sec=300, market=""):
        """
        런타임 로그 추가.
        dedup_sec: 동일 메시지가 이 시간(초) 이내에 이미 기록된 경우 스킵 (기본 300초=5분).
        타임스탬프는 파일에 KST로 저장하고, dedup 비교도 KST 기준으로 처리.
        """
        with self._global_lock("runtime_log_io"):
            fs = self._fs()
            market_key = self._market_key(market=market, symbol=symbol)
            runtime_path = self._runtime_log_path(market=market_key)
            raw_logs = []
            try:
                if fs.exists(runtime_path):
                    raw_logs = fs.read.json(runtime_path, default=[]) or []
                    if not isinstance(raw_logs, list):
                        raw_logs = []
            except Exception:
                raw_logs = []
            raw_logs = raw_logs[-299:]

            kst_now = self._now()
            for recent in reversed(raw_logs[-20:]):
                if recent.get("level") != level or recent.get("message") != message:
                    continue
                if recent.get("symbol", "") != symbol:
                    continue
                ts_str = str(recent.get("timestamp", "") or "")
                ts_dt = _TIME.to_kst(ts_str)
                if ts_dt is not None and (kst_now - ts_dt).total_seconds() < dedup_sec:
                    return

            entry = {
                "timestamp": self._timestamp(),
                "level": level,
                "message": message,
                "symbol": symbol,
                "market": market_key,
                "strategy_id": self.strategy._normalize_strategy(strategy_id),
                "meta": meta or {},
            }
            raw_logs.append(entry)
            fs.makedirs(self._data_root())
            fs.write.json(runtime_path, raw_logs)
            self._archive_runtime_log(fs, entry, market_key)

    # 12-01: runtime_logs_*.json keeps the last 300 entries, about 2.5 hours of
    # a PAPER session, so the direction-trend entries missed around 09:30 on
    # 11-26 and 11-30 could not be traced (per-ETF HOLD reasons, how long each
    # auto cycle and its retraining took). Every entry is also appended to
    # runtime_log_history/<ks|us>-YYYY-MM-DD.jsonl. Logging only: a failure
    # here never reaches the caller (often the order path).
    _RUNTIME_LOG_HISTORY_DIR = "runtime_log_history"
    _RUNTIME_LOG_HISTORY_MAX_FILE_BYTES = 20 * 1024 * 1024
    _RUNTIME_LOG_HISTORY_STATE = sys.__dict__.setdefault("_stock8_runtime_log_history", {})

    def _runtime_log_history_days(self):
        days = self._safe_int(self._config("daytrade_runtime_log_history_days", "30"), 30)
        return max(1, min(365, days))

    def _archive_runtime_log(self, fs, entry, market_key):
        state = self._RUNTIME_LOG_HISTORY_STATE
        error_key = ("last_error", f"{self._data_root()}|{market_key}")
        try:
            now = self._now()
            day = now.strftime("%Y-%m-%d")
            root = fs.abspath(f"{self._data_root()}/{self._RUNTIME_LOG_HISTORY_DIR}")
            os.makedirs(root, exist_ok=True)
            path = os.path.join(root, f"{str(market_key or 'KS').lower()}-{day}.jsonl")
            if os.path.exists(path) and os.path.getsize(path) >= self._RUNTIME_LOG_HISTORY_MAX_FILE_BYTES:
                raise RuntimeError(f"오늘 실행 로그 보관 파일 상한({self._RUNTIME_LOG_HISTORY_MAX_FILE_BYTES // (1024 * 1024)}MB) 도달: {os.path.basename(path)}")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            # A recovered archive reports the next failure again.
            state.pop(error_key, None)
            if state.get(("pruned", root)) != day:
                # Once a day; a file that could not be removed waits for tomorrow.
                state[("pruned", root)] = day
                self._prune_runtime_log_history(root, now)
        except Exception as exc:
            message = f"{type(exc).__name__}: {str(exc)[:200]}"
            if state.get(error_key) != message:
                state[error_key] = message
                try:
                    sys.stderr.write(f"[stock8] 실행 로그 보관 실패: {message}\n")
                except Exception:
                    pass

    def _prune_runtime_log_history(self, root, now):
        cutoff = (now - datetime.timedelta(days=self._runtime_log_history_days())).strftime("%Y-%m-%d")
        for name in os.listdir(root):
            prefix, _sep, rest = name.partition("-")
            if prefix in ("ks", "us") and rest.endswith(".jsonl") and len(rest) == 16 and rest[:10] < cutoff:
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    continue

    def _chunk_qty(self, budget, price):
        budget = self._safe_float(budget, 0)
        price = self._safe_float(price, 0)
        if budget <= 0 or price <= 0:
            return 0
        return int(budget / price)

    def _buy_buffer_ratio(self):
        ratio = self._safe_float(self._config("daytrade_buy_buffer_ratio", "0.985"), 0.985)
        if ratio <= 0 or ratio > 1:
            return 0.985
        return ratio

    def _buy_qty(self, budget, price):
        safe_budget = self._safe_float(budget, 0) * self._buy_buffer_ratio()
        return self._chunk_qty(safe_budget, price)

    def _market_buy_budget(self, seed, price, market="KS"):
        requested_seed_krw = self._safe_float(seed, 0)
        current_price = self._safe_float(price, 0)
        payload = {
            "requested_seed_krw": round(requested_seed_krw, 2),
            "budget_total": requested_seed_krw,
            "buy_budget": requested_seed_krw,
            "budget_currency": "KRW",
            "price_currency": "KRW",
            "usd_krw": 0.0,
        }
        if self._is_us_market(market) is False:
            return payload

        usd_krw = self._usd_krw_rate()
        buy_budget_usd = (requested_seed_krw / usd_krw) if requested_seed_krw > 0 and usd_krw > 0 else 0.0
        min_entry_usd = self._minimum_entry_seed(current_price, market=market)
        budget_total_usd = max(buy_budget_usd, min_entry_usd) if min_entry_usd > 0 else buy_budget_usd
        payload.update({
            "budget_total": round(budget_total_usd, 4),
            "buy_budget": round(buy_budget_usd, 4),
            "budget_currency": "USD",
            "price_currency": "USD",
            "usd_krw": round(usd_krw, 4),
            "min_entry_budget": round(min_entry_usd, 4),
        })
        return payload

    def _usd_krw_rate(self, cached_only=False):
        """USD/KRW for US budgets: balance, KIS present balance, then yfinance (cached 10 min)."""
        cached = _USD_KRW_CACHE.get("rate")
        if cached and (cached_only or _clock.time() - cached[0] < 600):
            return cached[1]
        if cached_only:
            return 0.0
        rate = 0.0
        sources = (
            lambda: self._fetch_kis_balance_raw().get("usd_krw", 0),
            lambda: self._broker().get_present_balance().get("usd_krw", 0),
            lambda: self._broker()._get_usd_krw_rate_fallback().get("rate", 0),
        )
        for source in sources:
            try:
                rate = self._safe_float(source(), 0)
            except Exception:
                rate = 0.0
            if rate > 0:
                _USD_KRW_CACHE["rate"] = (_clock.time(), rate)
                break
        return rate

    def _strategy_stop_pct(self, strategy_id, profile, market="KS"):
        """The stop-loss the backtest uses for a KS strategy, in percent.

        volume_breakout trains its own breakout_stop_loss_pct (grid 0.6-1.0,
        default 0.8). The live exits read the generic stop_loss_pct (1.5), so a
        breakout slot could lose about twice what its backtest allowed and was
        sized for a 1.5% stop.
        """
        profile = profile or {}
        if strategy_id == "volume_breakout" and not self._is_us_market(market):
            return abs(self._safe_float(profile.get("breakout_stop_loss_pct", 0.8), 0.8))
        return abs(self._safe_float(profile.get("stop_loss_pct", 1.5), 1.5))

    def _entry_stop_pct(self, symbol, strategy_id, market):
        """The hard stop the live exit enforces for this entry, in percent."""
        try:
            profile = self._profile_for(symbol, strategy_id=strategy_id, market=market)
        except Exception:
            profile = {}
        if self._is_us_market(market) and strategy_id in self._US_EXIT_LEVELS:
            return self._us_exit_levels(strategy_id, profile)[1]
        if self._is_us_market(market):
            return abs(self._safe_float((profile or {}).get("stop_loss_pct", 8.0), 8.0))
        return self._strategy_stop_pct(strategy_id, profile, market)

    def _risk_sized_entry_seed_krw(self, symbol, strategy_id, market, total_seed_krw, remaining_seed_krw):
        """Equal risk per entry: daytrade_risk_per_trade_pct of the seed at the stop.

        Tight stops get more capital and wide stops less, bounded to
        daytrade_min/max_position_pct of the seed and to what remains, so
        several positions fit and none dominates. It replaces "the first
        signal takes the whole seed" (KS) and "one share" (US).
        """
        total = max(0.0, self._safe_float(total_seed_krw, 0))
        remaining = max(0.0, self._safe_float(remaining_seed_krw, 0))
        if total <= 0 or remaining <= 0:
            return 0.0
        risk_pct = min(5.0, max(0.05, self._safe_float(self._config("daytrade_risk_per_trade_pct", "0.5"), 0.5)))
        max_pct = min(100.0, max(5.0, self._safe_float(self._config("daytrade_max_position_pct", "40"), 40)))
        min_pct = min(max_pct, max(1.0, self._safe_float(self._config("daytrade_min_position_pct", "10"), 10)))
        stop_pct = self._entry_stop_pct(symbol, strategy_id, market)
        size = total * risk_pct / stop_pct if stop_pct > 0 else total * min_pct / 100
        size = min(max(size, total * min_pct / 100), total * max_pct / 100)
        return round(min(size, remaining), 2)

    def _minimum_entry_seed_krw(self, price, market="US"):
        """The one-share US minimum entry, in the KRW the seed plumbing expects.

        execute_live divides a US seed by USD/KRW again; passing the USD
        minimum made every US auto entry order 0 shares. 1% headroom absorbs
        rate drift between this conversion and the budget's.
        """
        usd_krw = self._usd_krw_rate()
        if usd_krw <= 0:
            return 0.0
        return self._minimum_entry_seed(price, market=market) * usd_krw * 1.01

    def _minimum_entry_seed(self, price, market="KS"):
        base_price = self._safe_float(price, 0)
        if base_price <= 0:
            return 0.0
        ratio = self._buy_buffer_ratio()
        if ratio <= 0:
            ratio = 1.0
        required = max(base_price / ratio, base_price, 1.0)
        if self._buy_qty(required, base_price) < 1:
            required = (base_price + max(1.0, base_price * 0.001)) / ratio
        return float(required)

    _FINAL_ORDER_STATUSES = ("FILLED", "CANCELLED")

    # A domestic buy that may have reached KIS without an answer we could
    # book (transport error after the POST, or an error after acceptance).
    # Never re-sent; the rebuild counts it as nothing, the engine evidence as
    # its whole quantity (12-05 order-safety review C2).
    _SENT_UNKNOWN = "SENT_UNKNOWN"

    def _order_row_filled_qty(self, order, confirmed_sells_only=False):
        """Shares an order row moved, leaning towards holding less.

        An unconfirmed row never adds holdings: an unconfirmed buy counts
        nothing (AVEX/HUBS expired unfilled), an unconfirmed sell its whole
        quantity as before (ASPN's expired SELL_FULL).

        confirmed_sells_only (engine evidence, _engine_backed_qty: whether our
        own orders may still hold shares) leans the other way: a sell counts
        only what the broker reported filled, including SELL_MANUAL_NOW rows
        (status "", never fill-checked: 12-05 review R1), and a SENT_UNKNOWN
        buy counts its whole quantity."""
        status = str(order.get("status", "") or "").upper()
        requested = self._safe_int(order.get("qty", 0), 0)
        filled = self._safe_int(order.get("filled_qty", 0), 0)
        is_sell = str(order.get("action", "") or "").upper().startswith("SELL")
        if confirmed_sells_only:
            if is_sell and status not in self._FINAL_ORDER_STATUSES:
                return filled
            if not is_sell and status == self._SENT_UNKNOWN:
                return requested
        if status == "":
            return requested  # rows from before order status was recorded
        if is_sell and status not in self._FINAL_ORDER_STATUSES:
            return requested
        if filled > 0:
            return filled
        return requested if status == "FILLED" else 0

    # _append_order keeps the last this many rows of a symbol.
    _ORDER_ROWS_KEPT = 20

    def _order_history_maybe_truncated(self, state):
        """Whether the rows of the current position may have been cut off.

        _append_order keeps 20 rows. A full list proves the whole current
        position only when a row from before position_flat_at is still in
        it (rows are dropped oldest first)."""
        orders = list((state or {}).get("orders", []) or [])
        if len(orders) < self._ORDER_ROWS_KEPT:
            return False
        flat_at = str((state or {}).get("position_flat_at", "") or "")
        return not (flat_at and str((orders[0] or {}).get("timestamp", "") or "") < flat_at)

    def _engine_backed_qty(self, state):
        """Shares the day-trade engine's own orders may still hold.

        The order history rebuild, except that a sell counts only what the
        broker confirmed: a stop-loss resting at the lower limit, a KS
        pending sell the session reset cleared (LIVE runs no reconciliation),
        or a manual sell nobody fill-checked proves nothing sold; and a buy
        that may have reached KIS without an answer (SENT_UNKNOWN) may hold
        its whole quantity. Leaning towards our own holding here keeps such
        shares under the exit watch. The balance sync closes the lot once
        successful reads have left the symbol out for _FLAT_HISTORY_LAG_SEC
        (position_flat_at), so neither backs a later buy of the user's."""
        rebuilt = self._safe_int(self._state_order_open_position(state).get("qty", 0), 0)
        confirmed = self._safe_int(self._state_order_open_position(state, confirmed_sells_only=True).get("qty", 0), 0)
        return max(rebuilt, confirmed)

    def _engine_backs_holding(self, state):
        """Whether a broker balance of this symbol may be the engine's own.

        Engine evidence: an order still waiting for its fill, shares our own
        filled orders still hold (_engine_backed_qty), or a history that may
        have lost its opening rows (unknown: keep the status quo). A balance
        without any of these was bought outside the engine (12-05 order-safety
        review: LIVE 000660 3 / 005930 13, adopted with no order of ours)."""
        state = state or {}
        if state.get("pending_buy_order_no") or state.get("pending_sell_order_no"):
            return True
        if self._engine_backed_qty(state) > 0:
            return True
        return self._order_history_maybe_truncated(state)

    def _unbacked_adoption_allowed(self, symbol, market, adopt_setting, permissions):
        """Whether a domestic balance with no engine evidence may be managed.

        LIVE: never. The account also holds the user's own shares, and a
        managed balance is sold by the stop-loss and the 15:10 close rule,
        counted as used seed and in the daily loss. Unlocking a symbol must
        not turn the shares already there into day-trade shares.
        PAPER: the setting, for unlocked symbols only. The mock account holds
        the engine's lots; adoption recovers those the mock gateway did not
        confirm (10-14 233740 grace tests). permissions is the order policy
        (None: no policy known, False: the read failed, treated as locked)."""
        if self._is_us_market(market):
            return bool(adopt_setting)
        if not _PAPER_MODE or not adopt_setting:
            return False
        if permissions is None:
            return True
        if permissions is False:
            return False
        return (permissions.get("symbols", {}) or {}).get(str(symbol).strip().upper(), False) is False

    def _adopt_setting(self):
        return str(self._config("daytrade_adopt_broker_positions", "true") or "true").lower() == "true"

    _PERMISSIONS_UNREAD = object()

    def _unbacked_ledger_holding(self, state, permissions=_PERMISSIONS_UNREAD):
        """Managed shares (position_qty) of a domestic ledger row that the
        engine has no order evidence for and that adoption does not allow
        (LIVE: always), judged from the ledger alone.

        The balance sync demotes such a row on its next successful read. Until
        then (a failed or skipped read keeps the position_qty an earlier
        adoption left) the exit watch, the deleverage and the order path skip
        it: a lock released before that read must not let the stop-loss or
        the close rule sell the user's shares (12-05 order-safety review C1).
        0 for engine positions, US rows and adoptable PAPER rows."""
        state = state or {}
        market = state.get("market", "KS")
        qty = self._safe_int(state.get("position_qty", 0), 0)
        if qty <= 0 or self._is_us_market(market) or self._engine_backs_holding(state):
            return 0
        adopt = self._adopt_setting()
        if permissions is self._PERMISSIONS_UNREAD:
            permissions = self._sync_lock_permissions() if (_PAPER_MODE and adopt) else None
        if self._unbacked_adoption_allowed(state.get("symbol", ""), market, adopt, permissions):
            return 0
        return qty

    def lock_release_notice(self, symbol):
        """What unlocking a domestic symbol does to its day-trade ledger rows.

        Read-only (state file only, no broker call). requires_ack is set
        when unlocking would put shares the engine has no order evidence for
        under the exit watch: PAPER adoption, a ledger quantity above the
        engine's own (the user's shares mixed in), or a history that cannot
        tell. ack changes with that quantity, so a stale confirmation fails.

        blocked is set while a row still carries managed shares the next
        balance sync will show as the user's own (LIVE adoption leftovers
        before that sync): the unlock waits for the sync (12-05 review C1).
        RuntimeError when the ledger could not be read (never "empty")."""
        symbol = str(symbol or "").strip().upper()
        result = {"symbol": symbol, "notices": [], "requires_ack": False, "ack": "",
                  "blocked": False, "blocked_reason": "",
                  "managed_qty": 0, "unmanaged_qty": 0, "engine_qty": 0, "exposed_qty": 0}
        if not symbol or not re.fullmatch(r"[0-9][0-9A-Z]{5}", symbol):
            return result  # domestic codes only; US symbols keep their own lane
        state_map = self._load_state_map()
        if _state_unread(state_map):
            raise RuntimeError("단타 장부를 읽지 못했습니다.")
        state_map = state_map or {}
        adopt_setting = self._adopt_setting()
        # The symbol as it will be after unlocking.
        permissions_after = {"symbols": {symbol: False}}
        exposed = 0
        for key, state in state_map.items():
            if not isinstance(state, dict) or self._is_us_market(state.get("market", "KS")):
                continue
            if str(state.get("symbol", "") or "").strip().upper() != symbol:
                continue
            managed = max(0, self._safe_int(state.get("position_qty", 0), 0))
            unmanaged = max(0, self._safe_int(state.get("broker_unmanaged_qty", 0), 0)) \
                if state.get("broker_unmanaged_position") else 0
            engine_qty = self._engine_backed_qty(state)
            backed = self._engine_backs_holding(state)
            adopt_after = self._unbacked_adoption_allowed(symbol, state.get("market", "KS"), adopt_setting, permissions_after)
            result["managed_qty"] += managed
            result["unmanaged_qty"] += unmanaged
            result["engine_qty"] += engine_qty
            if not backed:
                # The next balance sync decides with the same predicate.
                own = managed + unmanaged
                if own <= 0:
                    continue
                if adopt_after:
                    exposed += own
                    result["notices"].append(
                        f"엔진 주문 근거가 없는 보유 {own:,}주가 단타 장부에 편입되어 있거나 편입됩니다. "
                        "잠금을 풀면 이 수량이 자동 손절·장마감 정리로 매도되고 단타 시드로 계산될 수 있습니다.")
                elif managed > 0:
                    # Still managed from an earlier adoption: the exit watch
                    # skips it already, but the ledger must say so first.
                    result["blocked"] = True
                    result["blocked_reason"] = (
                        f"단타 장부에 엔진 주문 근거 없이 관리 수량 {managed:,}주가 아직 남아 있습니다. "
                        "다음 잔고 동기화에서 개인 보유로 분류된 뒤에 잠금을 해제할 수 있습니다. "
                        "국내 단타 화면에서 새로고침해 잔고를 다시 읽은 뒤 다시 시도하세요.")
                    result["notices"].append(result["blocked_reason"])
                else:
                    result["notices"].append(
                        f"단타 장부에 엔진 주문 근거 없이 잡힌 기존 보유 {own:,}주는 개인 보유로 분류되어 자동매매 대상이 아닙니다. "
                        "잠금을 풀어도 이 수량은 자동 손절·장마감 정리·추가 매수·단타 시드 계산에 쓰이지 않고, "
                        "이 보유가 있는 동안 이 종목은 신규 매수하지 않습니다.")
                continue
            if self._order_history_maybe_truncated(state) and managed > 0:
                exposed += managed
                result["notices"].append(
                    f"주문 이력이 길어 엔진이 산 수량을 확인하지 못했습니다. 잠금을 풀면 장부 수량 {managed:,}주 전체가 "
                    "자동 손절·장마감 정리 대상이 됩니다. 이 중 개인 보유가 있다면 잠금을 유지하세요.")
                continue
            extra = managed - engine_qty
            if extra > 0:
                exposed += extra
                result["notices"].append(
                    f"장부 수량 {managed:,}주 중 엔진 주문 근거는 {engine_qty:,}주입니다. 잠금을 풀면 나머지 {extra:,}주"
                    "(개인 보유일 수 있음)도 함께 자동 손절·장마감 정리로 매도될 수 있습니다.")
        result["exposed_qty"] = exposed
        if exposed > 0:
            result["requires_ack"] = True
            result["ack"] = f"holdings-v1:{symbol}:{exposed}"
        return result

    def _state_order_open_position(self, state, confirmed_sells_only=False):
        """Shares the order history still holds open, and their average price.

        Only filled quantities count, and nothing before position_flat_at
        (a fill of ours that sold everything, or balances that left the
        symbol out for _FLAT_HISTORY_LAG_SEC in a row).
        12-02 PAPER 114800: an 11-13 BUY1 of 1317 shares left the account
        without a sell row, so every rebuild still held 1317 shares; that
        switched off the re-adoption grace, and it adopts any balance as a
        managed position even with daytrade_adopt_broker_positions=false.
        AVEX/HUBS expired unfilled and still counted 44 and 2 shares.
        The buy still waiting for its fill counts in full, as before.
        confirmed_sells_only: see _order_row_filled_qty."""
        state = state or {}
        orders = list(state.get("orders", []) or [])
        flat_at = str(state.get("position_flat_at", "") or "")
        pending_buy = str(state.get("pending_buy_order_no", "") or "")
        # KIS numbers orders per day; an older row may carry the same number.
        pending_placed_at = str(state.get("pending_buy_placed_at", "") or "")
        open_qty = 0
        open_cost = 0.0
        for order in orders:
            action = str(order.get("action", "") or "").upper()
            price = self._safe_float(order.get("price", 0), 0)
            if pending_buy and action.startswith("BUY") and self._same_order_no(order.get("order_no", ""), pending_buy) \
                    and str(order.get("timestamp", "") or "") >= pending_placed_at:
                qty = self._safe_int(order.get("qty", 0), 0)
            elif flat_at and str(order.get("timestamp", "") or "") < flat_at:
                continue
            else:
                qty = self._order_row_filled_qty(order, confirmed_sells_only=confirmed_sells_only)
            if qty <= 0 or price <= 0:
                continue
            if action.startswith("BUY"):
                open_qty += qty
                open_cost += price * qty
                continue
            if action.startswith("SELL") and open_qty > 0:
                sell_qty = min(open_qty, qty)
                avg_price = (open_cost / open_qty) if open_qty > 0 else 0.0
                open_qty -= sell_qty
                open_cost = max(0.0, open_cost - (avg_price * sell_qty))
                if open_qty <= 0:
                    open_qty = 0
                    open_cost = 0.0
        avg_price = (open_cost / open_qty) if open_qty > 0 else 0.0
        return {
            "qty": open_qty,
            "avg_price": round(avg_price, 4),
        }

    def _recommendation_price_cap(self, raw_price_cap):
        raw_price_cap = self._safe_float(raw_price_cap, 0)
        if raw_price_cap <= 0:
            return 0.0
        if raw_price_cap < 100000:
            return float(int(raw_price_cap / 1000.0) * 1000)
        return float(int(raw_price_cap / 10000.0) * 10000)

    # KS fees: 0.015% commission a side; stocks also pay 0.18% transaction tax
    # on the sale. Domestic ETFs and ETNs are exempt from that tax, but every
    # KS sale was charged it (122630 10-16: ₩55k of a ₩64.6k "fee").
    _KR_FEE_RATE = 0.00015
    _KR_STOCK_SELL_TAX = 0.0018
    _KR_FUND_BRANDS = (
        "KODEX", "TIGER", "RISE", "KBSTAR", "ACE", "SOL", "HANARO", "KOSEF", "PLUS", "ARIRANG", "KIWOOM",
        "TIMEFOLIO", "WON", "1Q", "BNK", "TREX", "FOCUS", "KOACT", "UNICORN", "TRUSTON", "DAISHIN343", "VITA",
        "마이다스", "에셋플러스", "히어로즈", "마이티",
    )

    def _kr_sell_tax_exempt(self, symbol="", name=""):
        """Domestic ETF/ETN, judged by name (or the static ETF and candidate lists)."""
        symbol = str(symbol or "").strip().upper()
        text = str(name or "").strip().upper()
        if not text:
            for item in list(getattr(self.strategy, "KR_REGIME_ETFS", []) or []) + list(getattr(self.strategy, "DEFAULT_CANDIDATES", []) or []):
                if str((item or {}).get("symbol", "") or "").strip().upper() == symbol:
                    text = str(item.get("name", "") or "").strip().upper()
                    break
        if not text:
            return False
        return "ETN" in text or any(text.startswith(brand + " ") for brand in self._KR_FUND_BRANDS)

    def _kr_sell_fee_rate(self, symbol="", name=""):
        tax = 0.0 if self._kr_sell_tax_exempt(symbol, name) else self._KR_STOCK_SELL_TAX
        return self._KR_FEE_RATE + tax

    def _break_even_price(self, avg_price, symbol="", name=""):
        avg_price = self._safe_float(avg_price, 0)
        if avg_price <= 0:
            return 0.0
        return avg_price * (1 + self._KR_FEE_RATE) / (1 - self._kr_sell_fee_rate(symbol, name))

    def _estimate_exit_net_profit(self, avg_price, exit_price, qty, symbol="", name=""):
        avg_price = self._safe_float(avg_price, 0)
        exit_price = self._safe_float(exit_price, 0)
        qty = self._safe_int(qty, 0)
        if avg_price <= 0 or exit_price <= 0 or qty <= 0:
            return 0.0
        gross = (exit_price - avg_price) * qty
        return gross - self._estimate_exit_total_fee(avg_price, exit_price, qty, symbol, name)

    def _estimate_exit_total_fee(self, avg_price, exit_price, qty, symbol="", name=""):
        avg_price = self._safe_float(avg_price, 0)
        exit_price = self._safe_float(exit_price, 0)
        qty = self._safe_int(qty, 0)
        if avg_price <= 0 or exit_price <= 0 or qty <= 0:
            return 0.0
        fee_buy = avg_price * qty * self._KR_FEE_RATE
        fee_sell = exit_price * qty * self._kr_sell_fee_rate(symbol, name)
        return fee_buy + fee_sell

    def _position_opened_at(self, state):
        state = state or {}
        orders = list(state.get("orders", []) or [])
        for item in orders:
            if str(item.get("action", "") or "").upper().startswith("BUY") is False:
                continue
            timestamp = str(item.get("timestamp", "") or "").strip()
            if timestamp != "":
                return timestamp
        first_buy_date = str(state.get("first_buy_date", "") or "").strip().replace("-", "")[:8]
        if len(first_buy_date) == 8:
            return f"{first_buy_date[:4]}-{first_buy_date[4:6]}-{first_buy_date[6:8]} 00:00:00"
        return ""

    def _active_position_sort_key(self, row):
        row = row or {}
        opened_at = str(row.get("opened_at", "") or "").strip()
        first_buy_date = str(row.get("first_buy_date", "") or "").strip().replace("-", "")[:8]
        if opened_at == "" and len(first_buy_date) == 8:
            opened_at = f"{first_buy_date[:4]}-{first_buy_date[4:6]}-{first_buy_date[6:8]} 00:00:00"
        symbol = str(row.get("symbol", "") or "")
        strategy_id = str(row.get("strategy_id", "") or "")
        return (opened_at == "", opened_at, symbol, strategy_id)

    def _aggregate_ticks_to_candle(self, symbol, market="KS"):
        """실시간 체결 틱을 모아 1분봉을 조립하여 반환. 데이터가 없으면 None 반환."""
        key = self._state_key(symbol, market)
        now = self._now()
        
        # 캐시 정리
        if key in self._AGGREGATED_CANDLES and (now - self._AGGREGATED_CANDLES[key]["last_ts"]).total_seconds() > self._AGGREGATED_CANDLES_TTL:
            del self._AGGREGATED_CANDLES[key]

        # KIS 실시간 체결가 API 호출
        try:
            ticks = self._broker().get_domestic_realtime_price_details(symbol)
            if not ticks:
                return None
        except Exception:
            return None

        if key not in self._AGGREGATED_CANDLES:
            self._AGGREGATED_CANDLES[key] = {"ticks": [], "last_ts": now}
        
        self._AGGREGATED_CANDLES[key]["ticks"].extend(ticks)
        self._AGGREGATED_CANDLES[key]["last_ts"] = now

        all_ticks = self._AGGREGATED_CANDLES[key]["ticks"]
        if not all_ticks:
            return None

        # 현재 분(minute)에 해당하는 틱만 필터링
        current_minute_ticks = [
            t for t in all_ticks 
            if t.get("timestamp") and t["timestamp"].minute == now.minute
        ]

        if not current_minute_ticks:
            return None

        # OHLCV 계산
        open_price = current_minute_ticks[0]["price"]
        high_price = max(t["price"] for t in current_minute_ticks)
        low_price = min(t["price"] for t in current_minute_ticks)
        close_price = current_minute_ticks[-1]["price"]
        volume = sum(t["volume"] for t in current_minute_ticks)

        return {
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
            "volume": volume,
            "timestamp": now.replace(second=0, microsecond=0),
        }

    _RESERVE_BORROW_END_HHMM = 1530

    def _ks_reserve_borrow_krw(self, market="KS"):
        """KRW the KS day trade may borrow from the infinite-buy reserve.

        10-19: the US LOC buys only need the money at the US session, so KS
        day trading may use up to daytrade_ks_reserve_borrow_krw of it during
        the KS session (weekdays before 15:30 KST). The KS close flatten
        returns it; afterwards the full reserve applies again."""
        if self._is_us_market(market):
            return 0.0
        amount = max(0.0, self._safe_float(self._config("daytrade_ks_reserve_borrow_krw", "0"), 0))
        if amount <= 0:
            return 0.0
        now = self._now()
        hhmm = now.hour * 100 + now.minute
        # 08:00 start: overnight the KS market is shut and the page showed a
        # borrowed seed at 02:00 that nothing could use.
        if now.weekday() >= 5 or hhmm < 800 or hhmm >= self._RESERVE_BORROW_END_HHMM:
            return 0.0
        return amount

    def infinite_buy_daily_reserve(self, use_cache_only=False):
        import math
        reserve_items = []
        reserve_usd = 0.0
        errors = []
        try:
            cycles = self.struct.engine.get_active_cycles()
        except Exception as exc:
            return {"reserve_usd": 0.0, "cycles": [], "cycle_count": 0,
                    "ready": False, "errors": ["무한매수 사이클 조회 실패: " + str(exc)]}
        for cycle in cycles:
            status = str(cycle.get("status", ""))
            if status not in ["ACTIVE", "HOLDING"]:
                continue
            current_round = self._safe_int(cycle.get("current_round", 0), 0)
            division_count = self._safe_int(cycle.get("division_count", 0), 0)
            remaining_investment = self._safe_float(cycle.get("remaining_investment", 0), 0)
            remaining_rounds = max(division_count - current_round, 0)
            if remaining_rounds <= 0 or remaining_investment <= 0:
                continue
            # Use the same order legs as the reservation scheduler, including
            # additional dip orders. A per-round average under-reserves cash.
            try:
                reference = self._safe_float(cycle.get("avg_price", 0), 0)
                if current_round <= 0 or self._safe_int(cycle.get("total_qty", 0), 0) <= 0 or reference <= 0:
                    if use_cache_only:
                        raise ValueError("첫 매수 기준 시세 확인 대기")
                    broker = self._broker()
                    with broker.request_options(timeout=3, retries=0):
                        quote = broker.get_current_price(cycle.get("symbol", ""))
                    reference = self._safe_float(quote.get("prev_close", 0), 0)
                    if reference <= 0:
                        raise ValueError("전일종가 확인 실패")
                # The plan is priced off the average here, but the dip floor
                # is about today's drop: use the cycle's last price, or keep
                # every leg (no floor) when it is unknown.
                dip_reference = self._safe_float(cycle.get("current_price", 0), 0)
                try:
                    decision = self.struct.engine.calculate_buy_decision(cycle, reference, dip_reference=dip_reference)
                except TypeError:
                    decision = self.struct.engine.calculate_buy_decision(cycle, reference)
                legs = decision.get("buy_orders") or ([decision] if decision.get("should_buy") else [])
                next_buy_usd = 0.0
                for leg in legs:
                    price = self._safe_float(leg.get("loc_price", 0), 0)
                    qty = self._safe_int(leg.get("order_qty", 0), 0)
                    if not math.isfinite(price) or price <= 0 or qty <= 0 or str(leg.get("order_type", "LOC")).upper() == "MARKET":
                        raise ValueError("확정되지 않은 매수 주문 금액")
                    next_buy_usd += price * qty
                # Gross limits plus a conservative fee/rounding allowance.
                next_buy_usd = round(next_buy_usd * 1.01, 2)
            except Exception as exc:
                errors.append(str(cycle.get("symbol", "")) + ": " + str(exc))
                continue
            reserve_usd += next_buy_usd
            reserve_items.append({
                "symbol": cycle.get("symbol", ""),
                "status": status,
                "current_round": current_round,
                "division_count": division_count,
                "next_buy_usd": round(next_buy_usd, 2),
            })
        return {
            "reserve_usd": round(reserve_usd, 2),
            "cycles": reserve_items,
            "cycle_count": len(reserve_items),
            "ready": not errors,
            "errors": errors,
        }

    def _fetch_kis_balance_raw(self):
        """
        KIS API로 실제 잔고를 반환 (sys 모듈 기반 프로세스 레벨 캐시 경유)

        sys 모듈 속성은 exec() 재실행/클래스 재생성에도 살아남음 → 진짜 2분 TTL.
        TTL: 120초.
        """
        import time as _t, sys as _sys
        now = _t.time()
        _CACHE_KEY = "_trading_kis_balance_cache_v2" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        _CACHE_TS_KEY = "_trading_kis_balance_cache_ts" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        _CACHE_TTL = 120.0

        cached = getattr(_sys, _CACHE_KEY, None)
        cached_ts = getattr(_sys, _CACHE_TS_KEY, 0.0)
        # A failed holdings read is retried after 15 s instead of standing in
        # for the account for two minutes; entries from before holdings_ok
        # existed are refetched.
        if cached and "holdings_ok" in cached:
            ttl = _CACHE_TTL if cached.get("holdings_ok") and cached.get("cash_ok", True) else 15.0
            if (now - cached_ts) < ttl:
                return cached

        krw_balance = 0.0
        deposit_krw = 0.0
        withdrawable_krw = 0.0
        balance_withdrawable_krw = 0.0
        usd_krw = 0.0
        same_day_sell_krw = 0.0
        same_day_buy_krw = 0.0
        domestic_eval_krw = 0.0
        foreign_eval_krw = 0.0
        usd_cash_balance_usd = 0.0
        present_usd_cash_usd = 0.0
        usd_cash_balance_krw = 0.0
        subscription_deposit_krw = 0.0
        d1_deposit_krw = 0.0
        d2_deposit_krw = 0.0
        present_total_asset_krw = 0.0
        direct_total_asset_krw = 0.0
        summary_total_asset_krw = 0.0
        domestic_holdings = []
        # True only when the domestic balance call itself answered. An empty
        # list after a failed call means "unknown", never "holds nothing".
        holdings_ok = False
        # True when either cash read (orderable amount or domestic balance)
        # answered. 12-01: both failed all morning (torn gateway state file)
        # and the budget silently read as ₩0 ("no free seed"); a failed read
        # is now named as such. Entries stay blocked either way.
        cash_ok = False
        cash_errors = []
        source = "manual"
        total_asset_source = "fallback"
        # 1순위: 주문가능금액 조회 (TTTC8908R) → 실제 매수 가능액(당일매도 재사용 포함)
        try:
            defaults = self.strategy.defaults()
            budget_symbol = defaults.get("symbol", "005930")
            domestic = self._broker().get_domestic_buying_power_info(symbol=budget_symbol, order_type="MARKET")
            if domestic.get("ok"):
                withdrawable_krw = self._safe_float(domestic.get("amount", 0), 0)
                source = f"buying_power:{domestic.get('source', 'ord_psbl_cash')}"
                cash_ok = True
            else:
                cash_errors.append("주문가능금액: " + str(domestic.get("message") or domestic.get("error") or "응답 실패")[:80])
        except Exception as exc:
            cash_errors.append(f"주문가능금액: {type(exc).__name__} {str(exc)[:80]}")
        # 2순위: 잔고조회는 당일 매수/매도 흐름 참고용으로만 사용한다.
        # 실주문 예산은 예수금총액이 아니라 현금최대가능 금액(TTTC8908R) 기준으로 계산한다.
        try:
            domestic_bal = self._broker().get_domestic_balance()
            same_day_sell_krw = self._safe_float(domestic_bal.get("same_day_sell_krw", 0), 0)
            same_day_buy_krw = self._safe_float(domestic_bal.get("same_day_buy_krw", 0), 0)
            _krw = self._safe_float(domestic_bal.get("krw_balance", 0), 0)
            if _krw > 0:
                deposit_krw = _krw
                krw_balance = _krw
            domestic_holdings = domestic_bal.get("holdings", []) or []
            holdings_ok = isinstance(domestic_bal.get("holdings", []), list)
            if holdings_ok:
                cash_ok = True
            else:
                cash_errors.append("국내 잔고: 응답 형식 이상")
            holdings_eval_krw = round(sum(
                self._safe_float(item.get("current_price", 0), 0) * self._safe_int(item.get("qty", 0), 0)
                for item in domestic_holdings
            ), 2)
            domestic_eval_krw = holdings_eval_krw
            raw_summary = domestic_bal.get("raw", {}).get("output2", {}) if isinstance(domestic_bal.get("raw", {}), dict) else {}
            if isinstance(raw_summary, list):
                raw_summary = raw_summary[0] if len(raw_summary) > 0 else {}
            if isinstance(raw_summary, dict):
                summary_domestic_eval = self._broker()._pick_first_amount(raw_summary, [
                    "evlu_amt_smtl_amt",
                ])
                if summary_domestic_eval > 0:
                    domestic_eval_krw = summary_domestic_eval
                subscription_deposit_krw = self._broker()._pick_first_amount(raw_summary, [
                    "subsc_amt",
                    "subsc_tot_amt",
                    "subsprc_amt",
                    "subsprc_tot_amt",
                    "req_ipos_amt",
                    "stck_subs_amt",
                    "subt_dps",
                ])
                d1_deposit_krw = self._broker()._pick_first_amount(raw_summary, [
                    "nxdy_excc_amt",
                    "prvs_rcdl_excc_amt",
                ])
                d2_deposit_krw = self._broker()._pick_first_amount(raw_summary, [
                    "d2_auto_rdpt_amt",
                    "nxdy_auto_rdpt_amt",
                ])
                summary_total_asset_krw = self._broker()._pick_first_amount(raw_summary, [
                    "tot_evlu_amt",
                    "nass_amt",
                    "bfdy_tot_asst_evlu_amt",
                    "tot_asst_amt",
                ])
            _wdw = self._safe_float(domestic_bal.get("withdrawable_krw", 0), 0)
            balance_withdrawable_krw = _wdw or _krw
            if balance_withdrawable_krw > withdrawable_krw:
                withdrawable_krw = balance_withdrawable_krw
                source = "domestic_balance:inquire-balance"
        except Exception as exc:
            cash_errors.append(f"국내 잔고: {type(exc).__name__} {str(exc)[:80]}")
        if deposit_krw <= 0 and withdrawable_krw > 0:
            deposit_krw = withdrawable_krw
        krw_balance = deposit_krw
        # 환율은 해외주식 잔고 API에서
        try:
            present = self._broker().get_present_balance()
            usd_krw = self._safe_float(present.get("usd_krw", 0), 0)
            present_total_asset_krw = self._safe_float(present.get("total_asset_krw", 0), 0)
            present_usd_cash_usd = self._safe_float(present.get("usd_cash_usd", 0), 0)
            if present_total_asset_krw > 0:
                total_asset_source = "present_balance.total_asset_krw"
        except Exception:
            pass
        try:
            overseas = self._broker().get_balance()
            usd_cash_balance_usd = max(self._safe_float(overseas.get("cash_balance", 0), 0), present_usd_cash_usd)
            foreign_eval_usd = self._safe_float(overseas.get("total_eval", 0), 0)
            if foreign_eval_usd <= 0:
                foreign_eval_usd = sum(self._safe_float(item.get("eval_amount", 0), 0) for item in (overseas.get("holdings", []) or []))
            foreign_eval_krw = round(foreign_eval_usd * usd_krw, 2) if usd_krw > 0 else 0.0
            usd_cash_balance_krw = round(usd_cash_balance_usd * usd_krw, 2) if usd_krw > 0 else 0.0
        except Exception:
            pass
        direct_total_asset_krw = round(
            balance_withdrawable_krw + domestic_eval_krw + foreign_eval_krw + usd_cash_balance_krw + subscription_deposit_krw,
            2,
        )
        fallback_total_asset_krw = round(balance_withdrawable_krw + domestic_eval_krw + foreign_eval_krw + subscription_deposit_krw, 2)
        # KIS total-asset summaries are net assets. `max_buy_amt`/orderable
        # cash may contain settlement credit or buying power and must never be
        # added to holdings then selected merely because it is larger. That
        # mistake allowed a 100M PAPER account to allocate roughly 250M.
        if summary_total_asset_krw > 0:
            total_asset_krw = summary_total_asset_krw
            total_asset_source = "domestic_balance.summary_total_asset_krw"
        elif present_total_asset_krw > 0:
            total_asset_krw = present_total_asset_krw
            total_asset_source = "present_balance.total_asset_krw"
        else:
            fallback_candidates = [value for value in (
                direct_total_asset_krw,
                fallback_total_asset_krw,
                d1_deposit_krw,
                d2_deposit_krw,
                balance_withdrawable_krw,
                deposit_krw,
            ) if self._safe_float(value, 0) > 0]
            total_asset_krw = min(fallback_candidates) if fallback_candidates else 0.0
            total_asset_source = "conservative_fallback_total_asset_krw"
        total_asset_krw = round(self._safe_float(total_asset_krw, 0), 2)
        raw = {
            "krw_balance": krw_balance,
            "deposit_krw": deposit_krw,
            "withdrawable_krw": withdrawable_krw,
            "holdings": domestic_holdings,
            "holdings_ok": holdings_ok,
            "cash_ok": cash_ok,
            "cash_error": "" if cash_ok else self._mask_cash_error("; ".join(cash_errors) or "잔고 조회 실패")[:240],
            "usd_krw": usd_krw,
            "same_day_sell_krw": same_day_sell_krw,
            "same_day_buy_krw": same_day_buy_krw,
            "domestic_eval_krw": domestic_eval_krw,
            "foreign_eval_krw": foreign_eval_krw,
            "usd_cash_balance_usd": usd_cash_balance_usd,
            "usd_cash_balance_krw": usd_cash_balance_krw,
            "subscription_deposit_krw": subscription_deposit_krw,
            "d1_deposit_krw": d1_deposit_krw,
            "d2_deposit_krw": d2_deposit_krw,
            "present_total_asset_krw": present_total_asset_krw,
            "direct_total_asset_krw": direct_total_asset_krw,
            "fallback_total_asset_krw": fallback_total_asset_krw,
            "summary_total_asset_krw": summary_total_asset_krw,
            "total_asset_krw": total_asset_krw,
            "source": source,
            "total_asset_source": total_asset_source,
        }
        # sys 모듈에 인메모리 캐시 저장 (exec() 재실행 후에도 유지)
        setattr(_sys, _CACHE_KEY, raw)
        setattr(_sys, _CACHE_TS_KEY, now)
        return raw

    def _recent_daytrade_allocation_performance(self, limit=160):
        """Return a lightweight, local-only score used for budget allocation."""
        result = {"sell_count": 0, "win_count": 0, "win_rate": 0.0, "realized_krw": 0.0}
        try:
            rows = self.struct.db("trade_log").rows(
                event_type__startswith="DT_",
                orderby="created",
                order="DESC",
                dump=max(20, min(500, self._safe_int(limit, 160))),
            ) or []
        except Exception:
            return result
        for row in rows:
            action = str(row.get("action", "") or "").upper()
            if not action.startswith("SELL") or self._safe_int(row.get("filled_qty", 0), 0) <= 0:
                continue
            realized = 0.0
            try:
                raw = json.loads(str(row.get("raw_response", "") or "{}"))
                runtime = raw.get("runtime", {}) if isinstance(raw, dict) else {}
                realized = self._safe_float(runtime.get("realized", raw.get("realized", 0)), 0)
            except Exception:
                realized = 0.0
            result["sell_count"] += 1
            result["realized_krw"] += realized
            if realized > 0:
                result["win_count"] += 1
            if result["sell_count"] >= 30:
                break
        if result["sell_count"] > 0:
            result["win_rate"] = round(result["win_count"] / result["sell_count"] * 100, 2)
        result["realized_krw"] = round(result["realized_krw"], 2)
        return result

    def _dynamic_daytrade_allocation(self, total_asset_krw=0, reserve_krw=0, requested_seed=0):
        enabled = str(self._config("daytrade_dynamic_allocation_enabled", "false") or "false").lower() == "true"
        total_asset_krw = max(0.0, self._safe_float(total_asset_krw, 0))
        reserve_krw = max(0.0, self._safe_float(reserve_krw, 0))
        requested_seed = max(0.0, self._safe_float(requested_seed, 0))
        performance = self._recent_daytrade_allocation_performance() if enabled else {
            "sell_count": 0, "win_count": 0, "win_rate": 0.0, "realized_krw": 0.0,
        }
        min_ratio = min(0.9, max(0.1, self._safe_float(self._config("daytrade_dynamic_min_ratio", "0.45"), 0.45)))
        max_ratio = min(0.95, max(min_ratio, self._safe_float(self._config("daytrade_dynamic_max_ratio", "0.80"), 0.80)))
        ratio = min(max_ratio, max(min_ratio, self._safe_float(self._config("daytrade_dynamic_base_ratio", "0.60"), 0.60)))
        reasons = [f"기준 {ratio * 100:.0f}%"]
        reserve_ratio = (reserve_krw / total_asset_krw) if total_asset_krw > 0 else 0.0
        if enabled and total_asset_krw > 0:
            if reserve_ratio <= 0.10:
                ratio += 0.10
                reasons.append("무한매수 당일 예약 부담 낮음 +10%p")
            elif reserve_ratio >= 0.25:
                ratio -= 0.10
                reasons.append("무한매수 예약 부담 높음 -10%p")
            if performance.get("sell_count", 0) >= 3:
                if performance.get("realized_krw", 0) > 0 and performance.get("win_rate", 0) >= 55:
                    ratio += 0.10
                    reasons.append("최근 단타 성과 양호 +10%p")
                elif performance.get("realized_krw", 0) < 0 or performance.get("win_rate", 0) < 40:
                    ratio -= 0.10
                    reasons.append("최근 단타 성과 부진 -10%p")
        ratio = min(max_ratio, max(min_ratio, ratio))
        allocation_cap_krw = max(0.0, total_asset_krw - reserve_krw)
        target_seed_krw = allocation_cap_krw if total_asset_krw <= 0 else min(allocation_cap_krw, total_asset_krw * ratio)
        if not enabled:
            target_seed_krw = requested_seed if requested_seed > 0 else allocation_cap_krw
            ratio = (target_seed_krw / total_asset_krw) if total_asset_krw > 0 else 0.0
            reasons = ["수동 설정 시드"]
        if _PAPER_MODE and requested_seed > 0:
            target_seed_krw = min(target_seed_krw, requested_seed)
            ratio = (target_seed_krw / total_asset_krw) if total_asset_krw > 0 else 0.0
            reasons.append("모의 설정 시드 상한 적용")
        return {
            "enabled": enabled,
            "ratio": round(ratio, 4),
            "target_seed_krw": round(max(0.0, target_seed_krw), 2),
            "allocation_cap_krw": round(allocation_cap_krw, 2),
            "reserve_ratio": round(reserve_ratio, 4),
            "reasons": reasons,
            "performance": performance,
        }

    def shared_budget_status(self, requested_seed=0, use_cache_only=False, market="KS"):
        """
        예산 상태 반환.
        use_cache_only=True: 캐시 없으면 KIS API 호출 없이 0으로 반환 (UI fast path용)
        """
        import time as _t, sys as _sys
        market_key = "US" if self._is_us_market(market) else "KS"
        reserve = self.infinite_buy_daily_reserve(use_cache_only=use_cache_only)
        _CACHE_KEY = "_trading_kis_balance_cache_v2" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        _CACHE_TS_KEY = "_trading_kis_balance_cache_ts" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        _CACHE_TTL = 120.0
        cached = getattr(_sys, _CACHE_KEY, None)
        cached_ts = getattr(_sys, _CACHE_TS_KEY, 0.0)
        cache_fresh = cached and (_t.time() - cached_ts) < _CACHE_TTL
        
        if use_cache_only and cache_fresh:
            raw = dict(cached or {})
            raw["source"] = f"cache_only:{raw.get('source', 'memory')}"
        elif use_cache_only:
            # 캐시 없음 → 빠른 응답 (잔고 0)
            raw = {"krw_balance": 0.0, "withdrawable_krw": 0.0, "usd_krw": 0.0,
                   "same_day_sell_krw": 0.0, "same_day_buy_krw": 0.0, "source": "cache_miss"}
        else:
            raw = self._fetch_kis_balance_raw()
        withdrawable_krw = raw["withdrawable_krw"]
        krw_balance = raw["krw_balance"]
        deposit_krw = self._safe_float(raw.get("deposit_krw", krw_balance), 0)
        # PAPER's domestic balance carries no rate. With an active infinite-buy
        # cycle the USD reserve then could not be converted, the budget failed
        # closed ("reserve_unavailable") and KS day trading got a ₩0 seed.
        usd_krw = self._safe_float(raw.get("usd_krw", 0), 0) or self._usd_krw_rate(cached_only=use_cache_only)
        same_day_sell_krw = self._safe_float(raw.get("same_day_sell_krw", 0), 0)
        same_day_buy_krw = self._safe_float(raw.get("same_day_buy_krw", 0), 0)
        domestic_eval_krw = self._safe_float(raw.get("domestic_eval_krw", 0), 0)
        foreign_eval_krw = self._safe_float(raw.get("foreign_eval_krw", 0), 0)
        usd_cash_balance_usd = self._safe_float(raw.get("usd_cash_balance_usd", 0), 0)
        usd_cash_balance_krw = self._safe_float(raw.get("usd_cash_balance_krw", 0), 0)
        subscription_deposit_krw = self._safe_float(raw.get("subscription_deposit_krw", 0), 0)
        d1_deposit_krw = self._safe_float(raw.get("d1_deposit_krw", 0), 0)
        d2_deposit_krw = self._safe_float(raw.get("d2_deposit_krw", 0), 0)
        present_total_asset_krw = self._safe_float(raw.get("present_total_asset_krw", 0), 0)
        direct_total_asset_krw = self._safe_float(raw.get("direct_total_asset_krw", 0), 0)
        fallback_total_asset_krw = self._safe_float(raw.get("fallback_total_asset_krw", 0), 0)
        summary_total_asset_krw = self._safe_float(raw.get("summary_total_asset_krw", 0), 0)
        total_asset_krw = self._safe_float(raw.get("total_asset_krw", 0), 0)
        source = raw["source"]
        total_asset_source = raw.get("total_asset_source", "fallback_total_asset_krw")
        us_orderable_amount_usd = 0.0
        us_orderable_amount_krw = 0.0
        us_combined_orderable_amount_usd = 0.0
        us_combined_orderable_amount_krw = 0.0
        us_estimated_orderable_amount_usd = 0.0
        us_estimated_orderable_qty = 0
        us_orderable_qty = 0
        us_cash_balance_usd = 0.0
        us_krw_auto_exchange_krw = 0.0
        us_krw_auto_exchange_estimate_usd = 0.0
        if market_key == "US" and not use_cache_only:
            try:
                us_defaults = self.strategy.us_defaults()
                budget_symbol = str(us_defaults.get("symbol", "TQQQ") or "TQQQ").upper()
                exchange = "NASD"
                for item in (self.strategy.us_candidate_universe() or []):
                    if str(item.get("symbol", "") or "").upper() == budget_symbol:
                        exchange = str(item.get("exchange", exchange) or exchange).upper()
                        break
                us_power = self._broker().get_buying_power_info(symbol=budget_symbol, exchange=exchange)
                if us_power.get("ok"):
                    us_orderable_amount_usd = self._safe_float(us_power.get("amount", 0), 0)
                    us_orderable_qty = max(0, self._safe_int(us_power.get("qty", 0), 0))
                    us_estimated_orderable_amount_usd = max(
                        us_orderable_amount_usd,
                        self._safe_float(us_power.get("estimated_amount", us_orderable_amount_usd), us_orderable_amount_usd),
                    )
                    us_estimated_orderable_qty = max(
                        us_orderable_qty,
                        self._safe_int(us_power.get("estimated_qty", us_orderable_qty), us_orderable_qty),
                    )
                    us_krw_auto_exchange_estimate_usd = self._safe_float(us_power.get("krw_auto_exchange_estimate_usd", 0), 0)
                    us_orderable_amount_krw = round(us_orderable_amount_usd * usd_krw, 2) if usd_krw > 0 else 0.0
                    us_combined_orderable_amount_usd = us_estimated_orderable_amount_usd
                    us_combined_orderable_amount_krw = round(us_combined_orderable_amount_usd * usd_krw, 2) if usd_krw > 0 else 0.0
                    source = f"us_buying_power:{us_power.get('source', 'ovrs_ord_psbl_amt')}"
            except Exception:
                pass
            try:
                overseas_balance = self._broker().get_balance() or {}
                us_cash_balance_usd = self._safe_float(overseas_balance.get("cash_balance", 0), 0)
            except Exception:
                us_cash_balance_usd = 0.0
            if withdrawable_krw > 0:
                us_krw_auto_exchange_krw = withdrawable_krw
        # 무한매수 예약금 차감 여부 콜록 (DB 콘피그)
        # Infinite-buy funding has priority; legacy bypass cannot spend it.
        ignore_reserve = False
        reserved_krw = 0.0
        reserve_borrow_krw = 0.0
        reserve_usd_covered = 0.0
        if market_key != "US":
            # 10-18: the KS seed is KRW only, yet the whole USD reserve was
            # taken from KRW even when the user had already exchanged dollars
            # for it. USD cash covers the reserve first. (The US budget counts
            # USD cash in its own tradable cash, so it keeps the full reserve.)
            reserve_usd_covered = min(max(0.0, reserve.get("reserve_usd", 0)), max(0.0, usd_cash_balance_usd))
        if ignore_reserve is False:
            reserved_krw = (reserve.get("reserve_usd", 0) - reserve_usd_covered) * usd_krw if usd_krw > 0 else 0.0
            reserve_borrow_krw = self._ks_reserve_borrow_krw(market_key)
        # withdrawable_krw는 TTTC8908R(주문가능금액) 기준이므로 당일매도분이 이미 포함됨.
        # same_day_sell_krw는 참고용 표시 전용 — 여기에 다시 더하면 이중계산 됨.
        intraday_usable_krw = 0.0  # 이중계산 방지: 주문가능금액에 이미 반영
        # D+1: 익일 주문가능금액(nxdy_excc_amt) — D+0에 D+1 결제분 추가된 증분액
        # D+2: D+2 자동상환금액(d2_auto_rdpt_amt) — D+2에 결제되는 증분액
        # 전체 사용 가능 예수금 = D+0 + D+1 + D+2 증분 합산
        if market_key == "US":
            tradable_cash_krw = max(us_combined_orderable_amount_krw, us_orderable_amount_krw + us_krw_auto_exchange_krw)
        else:
            # The broker orderable amount already accounts for settlement.
            # D+1/D+2 balances and private holdings are not additional cash.
            tradable_cash_krw = withdrawable_krw
        available_before_reserve = max(0.0, tradable_cash_krw)
        available_for_daytrade = max(0.0, available_before_reserve - reserved_krw)
        if reserve_borrow_krw > 0:
            # The borrow guarantees up to that much seed out of the reserve;
            # only the part the reserve actually blocked counts as borrowed.
            unreserved = available_for_daytrade
            available_for_daytrade = max(unreserved, min(reserve_borrow_krw, available_before_reserve))
            reserve_borrow_krw = available_for_daytrade - unreserved
            reserved_krw = max(0.0, reserved_krw - reserve_borrow_krw)
        reserve_ready = reserve.get("ready", True) and (reserve.get("reserve_usd", 0) <= 0 or usd_krw > 0)
        if not reserve_ready:
            available_for_daytrade = 0.0
        requested_seed = self._safe_float(requested_seed, 0)
        live_order_seed = available_for_daytrade
        portfolio = self.portfolio_usage(use_live_price=not use_cache_only, market_filter=market_key, sync_broker=not use_cache_only, budget_only=True)
        market_used_seed_krw = round(max(0.0, self._safe_float(portfolio.get("active_entry_seed_krw", portfolio.get("active_cost_krw", 0)), 0)), 2)
        cross_market_used_seed_krw = market_used_seed_krw
        if market_key == "US":
            try:
                shared_portfolio = self.portfolio_usage(use_live_price=not use_cache_only, sync_broker=not use_cache_only, budget_only=True)
                cross_market_used_seed_krw = round(max(0.0, self._safe_float(shared_portfolio.get("active_entry_seed_krw", shared_portfolio.get("active_cost_krw", market_used_seed_krw)), market_used_seed_krw)), 2)
            except Exception:
                cross_market_used_seed_krw = market_used_seed_krw
        used_seed_krw = max(market_used_seed_krw, cross_market_used_seed_krw)
        capacity_daytrade_seed_krw = round(max(0.0, available_for_daytrade + used_seed_krw), 2)
        _asset_cap = min(total_asset_krw, capacity_daytrade_seed_krw) if total_asset_krw > 0 else capacity_daytrade_seed_krw
        allocation = self._dynamic_daytrade_allocation(
            total_asset_krw=_asset_cap,
            # Capacity already excludes the reserve; never subtract twice.
            reserve_krw=0,
            requested_seed=requested_seed,
        )
        target_seed_krw = self._safe_float(allocation.get("target_seed_krw", requested_seed), requested_seed)
        total_seed_krw = round(min(max(used_seed_krw, target_seed_krw, 0.0), _asset_cap), 2)
        # Remaining strategy allocation cannot exceed unreserved broker cash.
        remaining_seed_krw = round(min(max(0.0, total_seed_krw - used_seed_krw), available_for_daytrade), 2)
        # Locked holdings never become additional cash or trading allocation.
        effective_seed = remaining_seed_krw
        position_count = self._safe_int(portfolio.get("position_count", 0), 0)
        max_symbols = self._auto_max_symbols(market=market_key)
        slot_min_key = "daytrade_us_min_slot_seed_krw" if market_key == "US" else "daytrade_ks_min_slot_seed_krw"
        min_slot_seed_krw = max(10000.0, self._safe_float(self._config(slot_min_key, self._config("daytrade_min_slot_seed_krw", "50000")), 50000))
        slot_target_count = min(max_symbols, max(position_count + (1 if remaining_seed_krw > 0 and position_count < max_symbols else 0), 1))
        available_slot_count = max(0, max_symbols - position_count)
        slot_seed_limit_krw = round(max(0.0, total_seed_krw / slot_target_count), 2) if total_seed_krw > 0 and slot_target_count > 0 else 0.0
        per_symbol_seed_krw = round(min(remaining_seed_krw, slot_seed_limit_krw if slot_seed_limit_krw > 0 else remaining_seed_krw), 2) if remaining_seed_krw > 0 else 0.0
        return {
            "market": market_key,
            # False when the latest KIS cash reads (this pass or the 15 s
            # failure cache) both failed; a cache miss is not a failure.
            "cash_ok": raw.get("cash_ok", True) is not False,
            "cash_error": str(raw.get("cash_error", "") or "") if raw.get("cash_ok", True) is False else "",
            "cash_max_krw": round(tradable_cash_krw, 2),
            "withdrawable_krw": round(withdrawable_krw, 2),
            "krw_balance": round(krw_balance, 2),
            "deposit_krw": round(deposit_krw, 2),
            "usd_krw": round(usd_krw, 4),
            "us_orderable_amount_usd": round(us_orderable_amount_usd, 2),
            "us_orderable_amount_krw": round(us_orderable_amount_krw, 2),
            "us_orderable_qty": us_orderable_qty,
            "us_estimated_orderable_amount_usd": round(us_estimated_orderable_amount_usd, 2),
            "us_estimated_orderable_qty": us_estimated_orderable_qty,
            "us_combined_orderable_amount_usd": round(us_combined_orderable_amount_usd, 2),
            "us_combined_orderable_amount_krw": round(us_combined_orderable_amount_krw, 2),
            "us_cash_balance_usd": round(us_cash_balance_usd, 2),
            "us_krw_auto_exchange_krw": round(us_krw_auto_exchange_krw, 2),
            "us_krw_auto_exchange_estimate_usd": round(us_krw_auto_exchange_estimate_usd, 2),
            "same_day_sell_krw": round(same_day_sell_krw, 2),
            "same_day_buy_krw": round(same_day_buy_krw, 2),
            "domestic_eval_krw": round(domestic_eval_krw, 2),
            "foreign_eval_krw": round(foreign_eval_krw, 2),
            "usd_cash_balance_usd": round(usd_cash_balance_usd, 2),
            "usd_cash_balance_krw": round(usd_cash_balance_krw, 2),
            "subscription_deposit_krw": round(subscription_deposit_krw, 2),
            "d1_deposit_krw": round(d1_deposit_krw, 2),
            "d2_deposit_krw": round(d2_deposit_krw, 2),
            "present_total_asset_krw": round(present_total_asset_krw, 2),
            "direct_total_asset_krw": round(direct_total_asset_krw, 2),
            "fallback_total_asset_krw": round(fallback_total_asset_krw, 2),
            "summary_total_asset_krw": round(summary_total_asset_krw, 2),
            "total_asset_krw": round(total_asset_krw, 2),
            "total_asset_source": total_asset_source,
            "intraday_usable_krw": round(intraday_usable_krw, 2),
            "available_before_reserve": round(available_before_reserve, 2),
            "infinite_buy_daily_reserve_usd": round(reserve.get("reserve_usd", 0), 2),
            "infinite_buy_daily_reserve_krw": round(reserve.get("reserve_usd", 0) * usd_krw if usd_krw > 0 else 0.0, 2),
            "infinite_buy_reserve_covered_usd": round(reserve_usd_covered, 2),
            "infinite_buy_reserve_borrowed_krw": round(reserve_borrow_krw, 2),
            "reserve_ignored": ignore_reserve,
            "applied_reserve_krw": round(reserved_krw, 2),
            "budget_status": "reserve_unavailable" if not reserve_ready else ("unavailable" if source == "cache_miss" else "ready"),
            "reserve_errors": reserve.get("errors", []),
            "budget_updated_at": self._now().isoformat(),
            "available_for_daytrade": round(available_for_daytrade, 2),
            "actual_orderable_seed_krw": round(available_for_daytrade, 2),
            "live_order_seed": round(live_order_seed, 2),
            "requested_seed": round(requested_seed, 2),
            "effective_daytrade_seed": round(effective_seed, 2),
            "capacity_daytrade_seed_krw": capacity_daytrade_seed_krw,
            "total_seed_krw": total_seed_krw,
            "market_used_seed_krw": market_used_seed_krw,
            "cross_market_used_seed_krw": cross_market_used_seed_krw,
            "used_seed_krw": used_seed_krw,
            "remaining_seed_krw": remaining_seed_krw,
            "seed_usage_pct": round((used_seed_krw / total_seed_krw * 100), 2) if total_seed_krw > 0 else 0.0,
            "position_count": position_count,
            "max_symbols": max_symbols,
            "slot_target_count": slot_target_count,
            "available_slot_count": available_slot_count,
            "slot_seed_limit_krw": slot_seed_limit_krw,
            "per_symbol_seed_krw": per_symbol_seed_krw,
            "portfolio": portfolio,
            "source": source,
            "reserve_cycles": reserve.get("cycles", []),
            "reserve_cycle_count": reserve.get("cycle_count", 0),
            "dynamic_allocation": allocation,
            "daytrade_allocation_ratio": round(self._safe_float(allocation.get("ratio", 0), 0) * 100, 2),
            "message": ("무한매수 예약금 무시 중 — 현금최대가능 전액을 단타 실주문에 사용합니다." if ignore_reserve
                else f"무한매수 당일 예약금 보존 · 단타 자동배분 {self._safe_float(allocation.get('ratio', 0), 0) * 100:.0f}% ({' / '.join(allocation.get('reasons', []))})"),
        }

    def _current_price(self, symbol, market="KS", fallback=0.0):
        try:
            # 1순위: 실시간 조립 캔들
            candle = self._aggregate_ticks_to_candle(symbol, market=market)
            if candle and self._safe_float(candle.get("close", 0), 0) > 0:
                return self._safe_float(candle.get("close", 0), 0)
            
            # 2순위: 스냅샷 캐시
            _session, bar = self._latest_snapshot(symbol, market=market)
            price = self._safe_float(bar.get("close", 0), 0)
            if price > 0:
                return price
        except Exception:
            pass
        return self._safe_float(fallback, 0)

    def portfolio_usage(self, use_live_price=True, market_filter=None, sync_broker=True, budget_only=False):
        rows = []
        active_market_value = 0.0
        active_cost_value = 0.0
        active_committed_seed = 0.0
        active_entry_seed = 0.0
        active_qty = 0
        positions = self.active_positions(sync_broker=sync_broker, use_live_price=use_live_price, market_filter=market_filter)
        # Budget excludes private locked holdings, while account exposure and
        # broker reconciliation retain every position. Never turn a lock into cash.
        permissions = None
        if budget_only:
            policy = getattr(self.struct, 'order_policy', None)
            if policy is not None:
                permissions = policy.read()  # Read failure must not free budget.
            elif not _PAPER_MODE:
                raise RuntimeError('단타 시드 계산에 필요한 종목 잠금을 확인하지 못했습니다.')
        for position in positions:
            qty = self._safe_int(position.get("position_qty", 0), 0)
            if qty <= 0:
                continue
            symbol = position.get("symbol", "")
            market = position.get("market", "KS")
            if budget_only:
                if self._is_infinite_buy_symbol(symbol, market):
                    continue
                if permissions is not None and permissions.get('symbols', {}).get(str(symbol).strip().upper(), not _PAPER_MODE) is not False:
                    continue
                if not self._is_us_market(market) and (
                        position.get("broker_unmanaged_position") or position.get("auto_managed") is False):
                    # The user's own shares (no engine evidence): neither used
                    # seed nor a day-trade slot, nor an add-on buy candidate.
                    # Seed stays capped by the broker's orderable cash.
                    continue
            if market_filter is not None and str(market).upper() != str(market_filter).upper():
                continue
            avg_price = self._safe_float(position.get("avg_price", 0), 0)
            current_price = self._safe_float(position.get("current_price", avg_price), avg_price)
            if use_live_price:
                current_price = self._current_price(symbol, market=market, fallback=current_price or avg_price)
            market_value = current_price * qty
            cost_value = avg_price * qty
            committed_seed = max(cost_value, market_value)
            active_market_value += market_value
            active_cost_value += cost_value
            active_committed_seed += committed_seed
            active_entry_seed += cost_value
            active_qty += qty
            rows.append({
                "symbol": symbol,
                "market": market,
                "name": position.get("name", self.strategy.symbol_name(symbol)),
                "strategy_id": position.get("strategy_id", "vrev"),
                "position_qty": qty,
                "avg_price": round(avg_price, 4),
                "current_price": round(current_price, 4),
                "position_value": round(market_value, 2),
                "position_cost": round(cost_value, 2),
                "entry_seed": round(cost_value, 2),
                "committed_seed": round(committed_seed, 2),
            })
        rows.sort(key=lambda x: x.get("position_value", 0), reverse=True)
        return {
            "active_value_krw": round(active_market_value, 2),
            "active_cost_krw": round(active_cost_value, 2),
            "active_market_value_krw": round(active_market_value, 2),
            "active_entry_seed_krw": round(active_entry_seed, 2),
            "active_committed_seed_krw": round(active_committed_seed, 2),
            "active_qty": active_qty,
            "active_positions": rows,
            "position_count": len(rows),
        }

    def _pnl_day(self, market, moment=None):
        """The trading day a P&L belongs to: KST date for KS, US session date for US."""
        moment = moment or self._now()
        return self._us_session_date(moment) if self._is_us_market(market) else moment.strftime("%Y-%m-%d")

    def _book_realized(self, state, realized):
        """Add a realized P&L (in the symbol's currency) to the lifetime and
        today's totals. realized_profit is lifetime: the session rollover
        carries it forward, so it cannot measure one day's loss."""
        realized = self._safe_float(realized, 0)
        state["realized_profit"] = round(self._safe_float(state.get("realized_profit", 0), 0) + realized, 2)
        day = self._pnl_day(state.get("market", "KS"))
        so_far = self._safe_float(state.get("daily_realized_profit", 0), 0) if state.get("daily_realized_date") == day else 0.0
        state["daily_realized_profit"] = round(so_far + realized, 2)
        state["daily_realized_date"] = day

    def daily_loss_status(self, requested_seed=0, use_live_price=True, use_cache_only=False, market=None):
        """Today's day-trade P&L in KRW against the daily loss limit.

        Realized counts only today's bookings (daily_realized_profit). The
        lifetime realized_profit made 9/3-10/1 losses on 069500/114800 count
        as today's (-1.97M vs the 1M limit) and blocked every KS entry on
        10-15 with no trade that day. US P&L is in USD and is converted. With
        `market`, only that lane's symbols count (KS and US have their own
        seeds); infinite-buy symbols never count.
        """
        today = self._now().strftime("%Y-%m-%d")
        state_map = self._load_state_map()
        want_us = None if market is None else self._is_us_market(market)
        usd_krw = None
        realized_profit = 0.0
        unrealized_profit = 0.0
        tracked_symbols = []
        for key in state_map:
            state = state_map.get(key, {}) or {}
            qty = self._safe_int(state.get("position_qty", 0), 0)
            session_date = str(state.get("session_date", "") or "")
            symbol = state.get("symbol", "")
            market = state.get("market", "KS")
            is_us = self._is_us_market(market)
            if want_us is not None and is_us != want_us:
                continue
            if self._is_infinite_buy_symbol(symbol, market="US" if is_us else market):
                continue
            pnl_day = self._pnl_day(market)
            booked_today = state.get("daily_realized_date") == pnl_day
            if qty <= 0 and session_date != today and not booked_today:
                continue
            avg_price = self._safe_float(state.get("avg_price", 0), 0)
            fallback_price = self._safe_float(state.get("last_price", avg_price), avg_price)
            if qty <= 0:
                current_price = 0.0
            elif use_live_price:
                current_price = self._current_price(symbol, market=market, fallback=fallback_price or avg_price)
            else:
                current_price = fallback_price if fallback_price > 0 else avg_price
            realized = self._safe_float(state.get("daily_realized_profit", 0), 0) if booked_today else 0.0
            unrealized = ((current_price - avg_price) * qty) if qty > 0 and avg_price > 0 else 0.0
            if is_us and (realized or unrealized):
                if usd_krw is None:
                    usd_krw = self._usd_krw_rate(cached_only=use_cache_only)
                    if usd_krw <= 0:
                        usd_krw = self._safe_float(self._config("daytrade_usd_krw_fallback", "1400"), 1400.0)
                realized *= usd_krw
                unrealized *= usd_krw
            realized_profit += realized
            unrealized_profit += unrealized
            tracked_symbols.append({
                "symbol": symbol,
                "market": market,
                "name": state.get("name", self.strategy.symbol_name(symbol)),
                "strategy_id": state.get("strategy_id", "vrev"),
                "realized_profit": round(realized, 2),
                "unrealized_profit": round(unrealized, 2),
                "position_qty": qty,
            })
        total_pnl = realized_profit + unrealized_profit
        loss_limit = abs(self._safe_float(self._config("daytrade_daily_loss_limit_krw", "150000"), 150000))
        soft_limit_reached = loss_limit > 0 and total_pnl <= (-1 * loss_limit)
        halt_enabled = str(self._config("daytrade_daily_loss_halt_enabled", "false") or "false").lower() == "true"
        halt_new_buys = halt_enabled and soft_limit_reached
        remaining_buffer = max(0.0, loss_limit + total_pnl) if loss_limit > 0 else 0.0
        seed = self.shared_budget_status(requested_seed=requested_seed, use_cache_only=use_cache_only)
        return {
            "session_date": today,
            "requested_seed": round(self._safe_float(requested_seed, 0), 2),
            "effective_seed": seed.get("effective_daytrade_seed", 0),
            "daily_loss_limit_krw": round(loss_limit, 2),
            "realized_profit": round(realized_profit, 2),
            "unrealized_profit": round(unrealized_profit, 2),
            "total_pnl": round(total_pnl, 2),
            "remaining_buffer": round(remaining_buffer, 2),
            "halt_enabled": halt_enabled,
            "soft_limit_reached": soft_limit_reached,
            "halt_new_buys": halt_new_buys,
            "tracked_symbols": tracked_symbols,
        }

    def kr_auto_cycle(self, requested_seed=0, force_recommend=False):
        if self._hard_locked():
            return self._hard_locked_result()
        if self.auto_enabled() is False:
            return {
                "executed": False,
                "message": "단타 자동운용이 비활성 상태입니다.",
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="KS"),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="KS"),
                "results": [],
                "candidates": [],
            }

        if not self._daytrade_market_open(market="KS"):
            return {
                "executed": False,
                "message": "국내 주식 시장이 열려있지 않습니다.",
                # The worker runs continuously so it can be ready at open.
                # Outside the session, never block the whole loop on fresh KIS
                # balance calls; the dashboard has its own explicit refresh.
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="KS", use_cache_only=True),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, use_cache_only=True, market="KS"),
                "results": [],
                "candidates": [],
            }

        # Logging only (once a day or on change); decides nothing.
        self._note_regime_trend_rules("KS")
        candidate_payload = self.auto_candidates(requested_seed=requested_seed, force_recommend=force_recommend, market="KS")
        self._append_runtime_log("info", "국내 단타 자동순환 시작", meta={
            "market": "KS",
            "requested_seed": round(self._safe_float(requested_seed, 0), 2),
            "candidate_count": len(candidate_payload.get("candidates", []) or []),
            "excluded_count": len(candidate_payload.get("excluded_by_price", []) or []),
            "position_count": self._safe_int(candidate_payload.get("position_count", 0), 0),
            "max_symbols": self._safe_int(candidate_payload.get("max_symbols", self._auto_max_symbols(market="KS")), self._auto_max_symbols(market="KS")),
            "remaining_seed_krw": round(self._safe_float(candidate_payload.get("remaining_seed_krw", 0), 0), 2),
        })

        effective_seed = self._safe_float(candidate_payload.get("effective_seed", 0), 0)
        remaining_seed_krw = self._safe_float(candidate_payload.get("remaining_seed_krw", effective_seed), effective_seed)
        tracked_position_count = self._safe_int(candidate_payload.get("position_count", 0), 0)
        excluded_by_price = candidate_payload.get("excluded_by_price", []) or []
        max_affordable = candidate_payload.get("max_affordable_per_share", 0)

        # Only renames the "no seed" stop when the cash reads failed; the
        # decision (no new entries this pass) is the one effective_seed <= 0
        # already made.
        cash_block = self._cash_read_block(candidate_payload, "KS") if effective_seed <= 0 else ""
        if cash_block:
            return {
                "executed": False,
                "message": cash_block,
                "cash_ok": False,
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="KS", use_cache_only=True),
                "results": [],
                "candidates": candidate_payload.get("candidates", []),
                "excluded_by_price": excluded_by_price,
                "max_affordable_per_share": max_affordable,
            }

        if effective_seed <= 0:
            return {
                "executed": False,
                "message": "단타에 사용할 수 있는 여유 시드가 없습니다.",
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="KS"),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="KS"),
                "results": [],
                "candidates": candidate_payload.get("candidates", []),
                "excluded_by_price": excluded_by_price,
                "max_affordable_per_share": max_affordable,
            }

        results = []
        executed_count = 0
        candidate_rows = self._with_regime_trend_candidates(list(candidate_payload.get("candidates", []) or []), candidate_payload)
        candidate_rows = self._with_momentum_candidates(candidate_rows, candidate_payload, market="KS")
        candidate_rows = self._without_paused_entries(candidate_rows)
        slot_seed_limit_krw = self._safe_float(candidate_payload.get("slot_seed_limit_krw", 0), 0)

        for item in candidate_rows:
            symbol = item.get("symbol", "")
            market = item.get("market", "KS")
            strategy_id = item.get("strategy_id", "vrev")
            remaining_slots = max(0, self._auto_max_symbols(market="KS") - tracked_position_count)
            is_new_entry = item.get("source") != "active_position"
            allocation_seed = 0.0
            min_required_seed = self._minimum_entry_seed(self._safe_float(item.get("last_price", 0), 0), market=market)

            if is_new_entry:
                if remaining_seed_krw <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "source": item.get("source", "leaderboard"),
                        "score": item.get("score", 0),
                        "executed": False,
                        "message": "남은 시드가 없어 신규 진입을 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "WARN",
                        "current_price": self._safe_float(item.get("last_price", 0), 0),
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue
                if remaining_slots <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "source": item.get("source", "leaderboard"),
                        "score": item.get("score", 0),
                        "executed": False,
                        "message": "보유 종목 수 상한에 도달해 신규 진입을 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "WARN",
                        "current_price": self._safe_float(item.get("last_price", 0), 0),
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue
                allocation_seed = max(
                    self._safe_float(item.get("entry_seed_krw", 0), 0),
                    min_required_seed,
                )
                if slot_seed_limit_krw > 0:
                    allocation_seed = min(allocation_seed, slot_seed_limit_krw)
                allocation_seed = min(remaining_seed_krw, allocation_seed)
            else:
                current_price = max(
                    self._safe_float(item.get("last_price", 0), 0),
                    self._safe_float(item.get("current_price", 0), 0),
                    0,
                )
                current_position_value = self._safe_float(item.get("position_value_krw", 0), 0)
                target_position_seed = slot_seed_limit_krw if slot_seed_limit_krw > 0 else remaining_seed_krw
                addable_seed = max(0.0, target_position_seed - current_position_value)
                allocation_seed = max(current_price, min(remaining_seed_krw, addable_seed)) if addable_seed > 0 else 0.0
                if allocation_seed <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "source": item.get("source", "active_position"),
                        "score": item.get("score", 0),
                        "executed": False,
                        "message": "종목당 시드 한도에 도달해 추가 매수를 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "SAFE",
                        "current_price": current_price,
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue

            before_seed = remaining_seed_krw
            try:
                outcome = self.execute_live(symbol, market=market, seed=allocation_seed, name=item.get("name", ""), strategy_id=strategy_id)
                action = str(outcome.get("action", "") or outcome.get("status", {}).get("signal", {}).get("action", "HOLD"))
                order_value = self._safe_float(outcome.get("order_value", 0), 0)
                runtime_payload = outcome.get("status", {}).get("runtime", {}) or {}
                if outcome.get("executed"):
                    executed_count += 1
                    if action.startswith("BUY"):
                        tracked_position_count += 1
                        remaining_seed_krw = max(0.0, remaining_seed_krw - max(order_value, 0))
                    elif action.startswith("SELL"):
                        tracked_position_count = max(0, tracked_position_count - 1)
                        remaining_seed_krw = min(effective_seed, remaining_seed_krw + max(order_value, 0))
                elif outcome.get("submitted") and action.startswith("BUY"):
                    # A broker-accepted order is committed capital even before
                    # the fill inquiry confirms it. Never allocate that money
                    # to another candidate in the same cycle.
                    tracked_position_count += 1
                    remaining_seed_krw = max(0.0, remaining_seed_krw - max(order_value, 0))
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "source": item.get("source", "leaderboard"),
                    "score": item.get("score", 0),
                    "executed": bool(outcome.get("executed", False)),
                    "submitted": bool(outcome.get("submitted", False)),
                    "message": outcome.get("message", ""),
                    "signal": outcome.get("status", {}).get("signal", {}).get("action", "HOLD"),
                    "risk_status": outcome.get("status", {}).get("runtime", {}).get("risk_status", "SAFE"),
                    "current_price": self._safe_float(outcome.get("status", {}).get("signal", {}).get("current_price", 0), 0),
                    "signal_reason": outcome.get("status", {}).get("signal", {}).get("reason", outcome.get("message", "")),
                    "runtime_issues": runtime_payload.get("issues", []),
                    "runtime_warnings": runtime_payload.get("warnings", []),
                    "order_value": round(order_value, 2),
                    "allocated_seed": round(allocation_seed, 2),
                    "remaining_seed_before": round(before_seed, 2),
                    "remaining_seed_after": round(remaining_seed_krw, 2),
                })
            except Exception as e:
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "source": item.get("source", "leaderboard"),
                    "score": item.get("score", 0),
                    "executed": False,
                    "message": str(e),
                    "signal": "ERROR",
                    "risk_status": "HALT",
                    "current_price": self._safe_float(item.get("last_price", 0), 0),
                    "runtime_issues": [str(e)],
                    "runtime_warnings": [],
                    "order_value": 0,
                    "allocated_seed": round(allocation_seed, 2),
                    "remaining_seed_before": round(before_seed, 2),
                    "remaining_seed_after": round(remaining_seed_krw, 2),
                })

        daily_loss = self.daily_loss_status(requested_seed=effective_seed, market="KS")
        try:
            entry_block = self._entry_block_from(excluded_by_price)
        except Exception as exc:
            entry_block = None
            self._append_runtime_log("warning", f"진입 차단 사유 표시 실패 (KS): {str(exc)[:120]}", dedup_sec=3600)
        message = f"국내 주식 자동 점검 완료. 후보 {len(candidate_rows)}개를 점검했습니다."
        if executed_count > 0:
            message = f"국내 단타 자동순환으로 {executed_count}건의 주문을 실행했습니다."
        elif len(candidate_rows) == 0 and entry_block:
            # 11-30: the gate entry used to be reported as a seed shortage.
            message = f"신규 진입 차단: {entry_block['reason']}"
        elif len(candidate_rows) == 0 and excluded_by_price:
            msg_names = ", ".join([x.get("name", x.get("symbol", "")) for x in excluded_by_price[:3]])
            message = f"시드 한도 때문에 신규 진입 가능한 국내 후보가 없습니다. ({msg_names})"
        elif daily_loss.get("halt_new_buys"):
            message = "일일 손실 제한에 도달해 국내 신규 단타 진입을 차단했습니다."

        payload = {
            "executed": executed_count > 0,
            "executed_count": executed_count,
            "message": message,
            "budget": self.shared_budget_status(requested_seed=requested_seed, market="KS"),
            "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="KS"),
            "portfolio": self.portfolio_usage(market_filter="KS"),
            "results": results,
            "candidates": candidate_payload.get("candidates", []),
            "excluded_by_price": excluded_by_price,
            "max_affordable_per_share": max_affordable,
            "max_symbols": candidate_payload.get("max_symbols", self._auto_max_symbols(market="KS")),
        }
        if entry_block:
            # Display only: a failure here must not drop the results above.
            try:
                payload["entry_block"] = entry_block
                if executed_count == 0:
                    payload["wait_summary"] = self._entry_block_wait_summary(entry_block, results, market="KS")
            except Exception as exc:
                self._append_runtime_log("warning", f"진입 차단 사유 표시 실패 (KS): {str(exc)[:120]}", dedup_sec=3600)
        return payload

    def _vrev_preflight_check(self, symbol, market, bar, profile):
        """vrev 라이브 진입 직전 하락 추세/과도한 이탈 위험 점검"""
        if hasattr(self.strategy, "vrev_entry_issues"):
            try:
                return list(self.strategy.vrev_entry_issues(bar, profile))
            except Exception:
                pass

        issues = []
        current_price = self._safe_float(bar.get("close", 0), 0)
        vwap = self._safe_float(bar.get("vwap", 0), 0)
        rsi_live = self._safe_float(bar.get("rsi14", 50), 50)
        min_live_entry_rsi = self._safe_float(profile.get("min_live_entry_rsi", profile.get("rsi_entry", 30)), 30)
        max_live_vwap_discount_pct = self._safe_float(profile.get("max_live_vwap_discount_pct", 0.8), 0.8)
        if current_price > 0 and vwap > 0:
            vwap_discount_pct = (1 - (current_price / vwap)) * 100
            if vwap_discount_pct > max_live_vwap_discount_pct:
                issues.append(f"VWAP 대비 하락 과다 ({vwap_discount_pct:.2f}% > 최대 {max_live_vwap_discount_pct:.1f}%)")
        if current_price > 0 and rsi_live < min_live_entry_rsi:
            issues.append(f"RSI {rsi_live:.1f} < 최소 {min_live_entry_rsi:.1f}")
        return issues

    def _live_strategy_allowed(self, strategy_id="vrev", market="KS"):
        if _PAPER_MODE:
            return True
        strategy_id = str(strategy_id or "").strip().lower()
        spec = self.strategy.strategy_spec(strategy_id)
        spec_market = str(spec.get("market", "KS") or "KS").upper()
        live_supported = bool(spec.get("live_supported", False))
        if self._is_us_market(market):
            return live_supported and spec_market == "US"
        return live_supported and spec_market != "US"

    def execute_live(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev", force=False, allow_buy=True, sync_broker=True, forced_sell_qty=None, force_reason="", current_price_override=0, precomputed_status=None, auto_exit=False):
        if str(symbol).strip().upper() == 'SOXL' or (str(market or '').upper() == 'US' and self._is_infinite_buy_symbol(symbol, market)):
            return {'executed': False, 'submitted': False, 'action': 'INFINITE_BUY_ONLY',
                    'order_value': 0, 'message': f'{str(symbol).strip().upper()}은 무한매수 진행 종목이라 단타 주문이 잠겨 있습니다.'}
        if str(strategy_id) == 'paper_momentum_ride' and not _PAPER_MODE or (
                str(strategy_id) == 'paper_regime_trend' and not self._regime_trend_enabled(market)):
            return {'executed': False, 'submitted': False, 'action': 'PAPER_ONLY',
                    'message': '이 전략은 국내 모의투자에서만 검증할 수 있습니다.', 'order_value': 0}
        if str(strategy_id).startswith('paper_selective_'):
            if not _PAPER_MODE or market != 'KS' or getattr(self.struct.kis_api, 'is_real', None) is not False:
                return {'executed': False, 'submitted': False, 'action': 'PAPER_ONLY',
                        'message': '이 전략은 KIS 국내 모의투자에서만 검증할 수 있습니다.', 'order_value': 0}
            # Never trust a previously computed BUY/SELL or force-liquidate a
            # private holding using this experimental strategy's permission.
            if force:
                return {'executed': False, 'submitted': False, 'action': 'FORCE_DISABLED', 'order_value': 0}
            if not self.auto_enabled('KS'):
                return {'executed': False, 'submitted': False, 'action': 'AUTO_OFF', 'order_value': 0}
            if not self._daytrade_market_open('KS'):
                return {'executed': False, 'submitted': False, 'action': 'WAIT_MARKET', 'order_value': 0}
            precomputed_status = None
        # Quotes and premarket research are not permission to submit PAPER
        # orders outside the supported regular session, including exits.
        if _PAPER_MODE and not _PAPER_CONTINUOUS and not self._daytrade_market_open(market):
            return {"executed": False, "submitted": False, "market_closed": True,
                    "action": "WAIT_MARKET", "order_value": 0,
                    "message": "모의투자 정규장 시작 대기 — 주문은 전송하지 않습니다.",
                    "status": precomputed_status or {}}
        # LIVE US matches PAPER: the US strategies are backtested on regular
        # hours and the live bars carry no premarket data, so a signal from
        # 04:00 ET on was judged on yesterday's bars. A forced order (manual
        # liquidation) remains the user's call.
        if not _PAPER_MODE and not force and str(market or "").upper() == "US" and not self._us_market_open():
            return {"executed": False, "submitted": False, "market_closed": True,
                    "action": "WAIT_MARKET", "order_value": 0,
                    "message": "미국 정규장(ET 09:30~16:00, 조기 폐장일 13:00) 외 시간 — 자동 주문은 전송하지 않습니다.",
                    "status": precomputed_status or {}}
        if self._hard_locked():
            return {
                "executed": False,
                "message": self._hard_lock_message(),
                "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                "action": "HARD_LOCKED",
                "order_value": 0,
                "hard_locked": True,
            }
        if self._feature_enabled() is False:
            return {
                "executed": False,
                "message": "단타 기능이 관리자 설정에서 비활성화되어 주문을 실행하지 않습니다.",
                "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                "action": "DISABLED",
                "order_value": 0,
            }
        lock = self._global_lock(f"order:{market}:{str(symbol).upper()}")
        if not lock.acquire(blocking=False):
            return {"executed": False, "submitted": False, "action": "ORDER_IN_FLIGHT",
                    "order_value": 0, "message": "같은 종목 주문 검증·체결 확인이 진행 중입니다."}
        try:
            return self._execute_live_locked(symbol, market, seed, name, strategy_id, force,
                allow_buy, sync_broker, forced_sell_qty, force_reason, current_price_override, precomputed_status,
                auto_exit=auto_exit)
        finally:
            lock.release()

    # 10-17: the PC slept at 02:53 in the middle of a cycle. At 08:37 the
    # thread resumed and sent an SOXS BUY from that 6-hour-old signal, after
    # the US close (it failed only because the network was still down).
    _MAX_SIGNAL_AGE_SEC = 120

    def _order_blocked_reason(self, started_at, action, market):
        """Checked right before a broker order: signal age and, for buys, the session."""
        age = _clock.time() - started_at
        if age > self._MAX_SIGNAL_AGE_SEC:
            return f"신호 계산 후 {int(age)}초가 지나 주문하지 않습니다 (PC 절전·지연 후 오래된 신호)."
        if str(action).startswith("BUY"):
            if self._is_us_market(market):
                open_now = self._us_market_open() or self._us_premarket_open()
            else:
                open_now = self._daytrade_market_open(market="KS")
            if not open_now:
                return "주문 시점에 장이 닫혀 있어 매수하지 않습니다."
        return ""

    # KIS rejections that a retry cannot fix. 11-16 PAPER: after the mock
    # account stopped taking orders ("모의투자 주문이 불가한 계좌입니다") the
    # engine kept re-sending: 114800 SELL 34x (every 20-30 s), 251340 BUY 35x
    # (every ~6 min), AVEX/HUBS SELL ~50x, tripping EGW00201 rate limits.
    # 252670 BUY was re-sent every 5-6 min for three days although KIS
    # answered "매매불가 종목". The broker exception carries msg1, not msg_cd,
    # so only the message text is matched (digits could hit CANO/qty/price).
    # 11-17~ the same mock account answered "모의투자 신청내역을 확인하세요".
    _ACCOUNT_REJECT_MARKERS = ("주문이 불가한 계좌", "모의투자 신청내역")
    _SYMBOL_REJECT_MARKERS = ("매매불가 종목",)
    # Classified for logs/tests only; the regular failure cooldown handles it.
    _RATE_LIMIT_MARKERS = ("EGW00201", "초당 거래건수")
    # The broker holds none of the shares we tried to sell. Only the balance
    # cache is dropped: the answer is no balance read, so position_qty stays.
    _NO_HOLDING_MARKERS = ("잔고내역이 없습니다",)

    class OrderBackoff(Exception):
        """Raised by _submit_order instead of sending; nothing reached the broker."""

    @classmethod
    def _order_rejection_kind(cls, message):
        """'account' | 'symbol' | 'rate' | 'no_holding' | 'other' for a broker order error."""
        text = str(message or "")
        if any(marker in text for marker in cls._ACCOUNT_REJECT_MARKERS):
            return "account"
        if any(marker in text for marker in cls._SYMBOL_REJECT_MARKERS):
            return "symbol"
        if any(marker in text for marker in cls._RATE_LIMIT_MARKERS):
            return "rate"
        if any(marker in text for marker in cls._NO_HOLDING_MARKERS):
            return "no_holding"
        return "other"

    def _account_halt_key(self, market="KS"):
        """Process-wide halt records, one per account and market lane.

        Keyed by account (PAPER users each have their own mock account) and by
        lane, so a rejection of overseas orders never stops domestic exits."""
        store_key = "_trading_daytrade_account_halt"
        store = getattr(sys, store_key, None)
        if not isinstance(store, dict):
            store = {}
            setattr(sys, store_key, store)
        try:
            account = str(self.struct.live_data_scope or "")
        except Exception:
            account = ""
        lane = "US" if self._is_us_market(market) else "KS"
        return store, f"{'paper' if _PAPER_MODE else 'live'}:{account or 'default'}:{lane}"

    def _account_sell_probe_sec(self):
        return max(60, self._safe_int(self._config("daytrade_account_reject_sell_probe_sec", "120"), 120))

    def _account_buy_probe_sec(self):
        return max(300, self._safe_int(self._config("daytrade_account_reject_buy_probe_sec", "1800"), 1800))

    def _account_halt_status(self, market="KS"):
        store, key = self._account_halt_key(market)
        halt = store.get(key)
        return dict(halt) if isinstance(halt, dict) else None

    def _record_account_halt(self, message, market="KS"):
        store, key = self._account_halt_key(market)
        with self._global_lock("account_halt"):
            previous = store.get(key) if isinstance(store.get(key), dict) else {}
            now = _clock.time()
            next_buy = self._safe_float(previous.get("next_buy_probe", 0), 0)
            store[key] = {
                "since": previous.get("since") or self._timestamp(),
                "message": str(message or "")[:300],
                "next_sell_probe": now + self._account_sell_probe_sec(),
                # Separate slots: a rejected buy probe never delays a sell probe.
                "next_buy_probe": next_buy if next_buy > now else now + self._account_buy_probe_sec(),
                "rejections": self._safe_int(previous.get("rejections", 0), 0) + 1,
            }
            return dict(store[key])

    def _clear_account_halt(self, market="KS"):
        store, key = self._account_halt_key(market)
        with self._global_lock("account_halt"):
            cleared = store.pop(key, None)
        if cleared:
            try:
                self._append_runtime_log("info", "계좌 주문 접수가 다시 확인되어 자동 주문 정지를 해제했습니다.",
                                         market="US" if self._is_us_market(market) else "KS")
            except Exception:
                pass

    def _account_halt_issue(self, action="", market="KS"):
        """Why an order of `action` may not go out now ('' = it may). No side effects.

        While halted, one sell per short interval and one buy per long
        interval may go out, so exits are not held for long and a recovered
        account is noticed even with nothing to sell."""
        halt = self._account_halt_status(market)
        if not halt:
            return ""
        is_sell = str(action).startswith(("SELL", "PRE_SELL"))
        next_probe = self._safe_float(halt.get("next_sell_probe" if is_sell else "next_buy_probe", 0), 0)
        if _clock.time() >= next_probe:
            return ""
        probe_at = datetime.datetime.fromtimestamp(next_probe).strftime("%H:%M:%S")
        return (f"KIS가 계좌 주문을 거부해 자동 주문을 정지했습니다 ({halt.get('since', '')}부터 · "
                f"{'매도' if is_sell else '매수'}는 {probe_at}에 한 건만 다시 시도). KIS 모의투자/계좌 상태를 확인해 주세요.")

    def _submit_order(self, send, *args, market="KS", side="SELL", **kwargs):
        """Send one broker order; the account-halt slot is taken right here.

        Taking the probe slot only at the moment of sending means paths that
        stop before sending (budget, session, signal age) never use it up.
        An accepted order lifts the halt; a shadow order proves nothing."""
        store, key = self._account_halt_key(market)
        with self._global_lock("account_halt"):
            halt = store.get(key)
            if isinstance(halt, dict):
                is_sell = str(side).upper().startswith("SELL")
                slot = "next_sell_probe" if is_sell else "next_buy_probe"
                if _clock.time() < self._safe_float(halt.get(slot, 0), 0):
                    raise self.OrderBackoff(self._account_halt_issue("SELL" if is_sell else "BUY", market))
                halt[slot] = _clock.time() + (self._account_sell_probe_sec() if is_sell else self._account_buy_probe_sec())
        order = send(*args, **kwargs)
        if not (order or {}).get("shadow"):
            self._clear_account_halt(market)
        return order

    def _buy_blocked_today(self, state):
        today = self._now().strftime("%Y-%m-%d")
        if str((state or {}).get("buy_blocked_date", "") or "") == today:
            return str((state or {}).get("buy_blocked_reason", "") or "매매불가 종목")
        return ""

    @staticmethod
    def _failure_cooldown_group(action):
        action = str(action or "").upper()
        return "SELL" if action.startswith("SELL") else action

    def _order_failure_cooldown_issue(self, state, action):
        """Wait after a rejected order before sending the same kind again.

        All SELL_* exits share one cooldown: SELL_FULL and SELL_STOP_LOSS
        alternating must not each re-send on their own clock."""
        failure_at = str((state or {}).get("last_order_failure_at", "") or "")
        failure_action = str((state or {}).get("last_order_failure_action", "") or "")
        if not failure_at:
            return ""
        if failure_action and self._failure_cooldown_group(failure_action) != self._failure_cooldown_group(action):
            return ""
        try:
            failure_ts = datetime.datetime.strptime(failure_at, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
        failure_age = max(0, int((self._now().replace(tzinfo=None) - failure_ts).total_seconds()))
        configured = max(30, self._safe_int(self._config("daytrade_order_failure_cooldown_sec", "300"), 300))
        # 손절 주문은 신속히 다시 시도하되 API 폭주는 막는다.
        cooldown = min(configured, 30) if str(action).upper().startswith("SELL") else configured
        if failure_age < cooldown:
            return f"최근 {failure_action or action} 주문 실패 후 재시도 대기 중 ({cooldown - failure_age}초)"
        return ""

    def _blocked_order_result(self, reason, status, action, symbol, market, strategy_id):
        self._append_runtime_log("warning", f"{symbol} 주문 보류: {reason}", symbol=symbol, strategy_id=strategy_id, market=market)
        return {"executed": False, "submitted": False, "action": "STALE_SIGNAL", "status": status,
                "order_value": 0, "message": reason}

    def _personal_holding_buy_issue(self, symbol, market, state, latest_state):
        """Why a domestic buy must not go out because the account holds shares
        of the symbol the engine did not buy ("" = none).

        A buy of ours would make them part of the managed balance (the broker
        sums one holding per symbol), and the exit watch would then sell them
        too. Judged from the ledger's mark and, at order time, from the
        balance (cached, 120 s) against the ledger's engine evidence: a KS
        session reset or a sync not yet run must not let the buy through
        (12-05 review C3). An unreadable balance refuses this buy only."""
        rows = [row for row in (state, latest_state) if isinstance(row, dict)]
        own_qty = max([self._safe_int(row.get("broker_unmanaged_qty", 0), 0) for row in rows], default=0)
        if own_qty > 0 or any(row.get("broker_unmanaged_position") for row in rows):
            return (f"엔진이 사지 않은 보유 {own_qty:,}주가 있는 종목이라 신규 매수하지 않습니다 "
                    "(매수하면 그 보유분까지 단타 청산 대상이 됩니다).")
        try:
            balance = self._fetch_kis_balance_raw() or {}
        except Exception:
            balance = {}
        holdings = balance.get("holdings")
        if balance.get("holdings_ok", True) is False or not isinstance(holdings, list):
            return "국내 잔고를 읽지 못해 이 종목의 개인 보유 여부를 확인할 수 없어 신규 매수를 보류합니다."
        code = str(symbol or "").strip().upper()
        held = sum(max(0, self._safe_int((item or {}).get("qty", 0), 0)) for item in holdings
                   if str((item or {}).get("symbol", "") or "").strip().upper() == code)
        if held <= 0:
            return ""
        ledger = latest_state if isinstance(latest_state, dict) else (state or {})
        if self._engine_backs_holding(ledger):
            return ""
        if self._unbacked_adoption_allowed(code, market, self._adopt_setting(),
                                           self._sync_lock_permissions() if _PAPER_MODE else None):
            return ""  # PAPER: the next sync adopts it as before
        return (f"엔진 주문 근거가 없는 보유 {held:,}주가 잔고에 있는 종목이라 신규 매수하지 않습니다 "
                "(매수하면 그 보유분까지 단타 청산 대상이 됩니다).")

    def _execute_live_locked(self, symbol, market, seed, name, strategy_id, force,
                             allow_buy, sync_broker, forced_sell_qty, force_reason,
                             current_price_override, precomputed_status, auto_exit=False):
        started_at = _clock.time()
        strategy_id = self.strategy._normalize_strategy(strategy_id)
        if isinstance(precomputed_status, dict):
            previous = precomputed_status.get("state", {}) or {}
            current = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
            if (str((precomputed_status.get("signal", {}) or {}).get("action", "")).startswith("SELL")
                    and self._safe_int(previous.get("position_qty", 0), 0) > 0
                    and self._safe_int(current.get("position_qty", 0), 0) <= 0):
                return {"executed": False, "submitted": False, "action": "STALE_SIGNAL",
                        "order_value": 0, "message": "이미 청산된 포지션의 이전 매도 신호를 폐기했습니다."}
        status = precomputed_status if isinstance(precomputed_status, dict) else self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id, sync_broker=sync_broker, allow_buy=allow_buy, current_price_override=current_price_override)
        signal = status.get("signal", {}) or {}
        state = status.get("state", {}) or {}
        runtime = status.get("runtime", {}) or {}
        latest_state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        if any(row.get("pending_buy_order_no") or row.get("pending_sell_order_no") for row in (state, latest_state)):
            return {"executed": False, "submitted": False, "action": "PENDING_ORDER",
                    "order_value": 0, "status": status,
                    "message": "기존 주문의 체결·취소 확정 대기 중입니다. 추가 주문은 전송하지 않습니다."}
        action = str(signal.get("action", "HOLD") or "HOLD")
        qty = max(0, self._safe_int(signal.get("order_qty", 0), 0))
        current_price = self._safe_float(signal.get("current_price", 0), 0)
        if force and allow_buy is False and not self._is_us_market(market):
            held_qty = max(0, self._safe_int(state.get("position_qty", 0), 0))
            requested_forced_qty = held_qty if forced_sell_qty is None else self._safe_int(forced_sell_qty, 0)
            forced_qty = min(held_qty, max(0, requested_forced_qty))
            if forced_qty > 0:
                action = "SELL_DELEVERAGE"
                qty = forced_qty
                signal.update({
                    "action": action,
                    "order_qty": forced_qty,
                    "reason": force_reason or "총 주식 노출액이 순자산 한도를 초과해 위험 축소 매도",
                    "forced_deleverage": True,
                })
                status["signal"] = signal

        # Every broker order needs an auditable thesis. PAPER is where this
        # discipline must be proven, so it does not bypass the evidence gate.
        evidence_issues = []
        reason_text = str(signal.get("reason", "") or "").strip()
        price_source = str(signal.get("price_source", "") or "").strip().lower()
        if action != "HOLD" and len(reason_text) < 8:
            evidence_issues.append("구체적인 매매 사유가 없습니다.")
        if action != "HOLD" and not self._is_us_market(market):
            # Managed shares the engine has no order evidence for, left by an
            # earlier adoption until the next successful balance sync: no
            # stop-loss, close rule, deleverage or add-on buy on them (12-05
            # review C1; the exit watch already leaves them out).
            unbacked_qty = self._unbacked_ledger_holding(latest_state if isinstance(latest_state, dict) else state)
            if unbacked_qty > 0:
                evidence_issues.append(
                    f"엔진 주문 근거가 없는 장부 수량 {unbacked_qty:,}주라 자동 주문을 내지 않습니다 "
                    "(다음 잔고 동기화에서 개인 보유로 분류).")
        if action.startswith("BUY"):
            try:
                ownership_issue = self.strategy.daytrade_entry_issue(symbol)
            except Exception:
                ownership_issue = '전략별 종목 소유 확인 실패로 신규 매수를 보류합니다.'
            if ownership_issue:
                evidence_issues.append(ownership_issue)
            if not self._is_us_market(market) and allow_buy is not False:
                if any(self._sent_unknown_buy_open(row) for row in (state, latest_state) if isinstance(row, dict)):
                    evidence_issues.append("이전 매수 주문이 응답 불명이라 잔고에서 결과가 확인될 때까지 이 종목은 다시 매수하지 않습니다.")
                personal_issue = self._personal_holding_buy_issue(symbol, market, state, latest_state)
                if personal_issue:
                    evidence_issues.append(personal_issue)
            if current_price <= 0 or qty <= 0:
                evidence_issues.append("유효한 현재가 또는 주문수량이 없습니다.")
            if price_source == "kis_quote_stale":
                evidence_issues.append("KIS 시세 갱신 실패(묵은 시세)로 신규 매수에 사용할 수 없는 가격 출처입니다: kis_quote_stale")
            elif price_source in ("", "error_fallback", "state", "state_cache"):
                evidence_issues.append(f"신규 매수에 사용할 수 없는 가격 출처입니다: {price_source or '없음'}")
            if list(signal.get("preflight_issues", []) or []):
                evidence_issues.extend(str(item) for item in signal.get("preflight_issues", []) if str(item).strip())
        if evidence_issues:
            message = "매매 근거 검증 실패: " + " / ".join(evidence_issues[:4])
            self._append_runtime_log(
                "warning",
                f"{symbol} 주문 차단: {message}",
                symbol=symbol,
                strategy_id=strategy_id,
                meta=self._compact_runtime_meta(status, {"evidence_issues": evidence_issues}),
            )
            return {
                "executed": False,
                "message": message,
                "status": status,
                "action": action,
                "order_value": 0,
                "evidence_blocked": True,
            }
        order_value = round(current_price * qty, 2)
        breakout_meta = signal.get("breakout_meta")


        self._append_runtime_log(
            "info",
            f"{symbol} 실행 판단: {action} · {signal.get('reason', '')}",
            symbol=symbol,
            strategy_id=strategy_id,
            meta=self._compact_runtime_meta(status, {
                "seed": round(self._safe_float(seed, 0), 2),
                "force": bool(force),
                "allow_buy": bool(allow_buy),
                "order_value": order_value,
            }),
        )

        if action.startswith("BUY") and allow_buy is False:
            message = "자동청산 감시 모드라 신규 매수는 실행하지 않습니다."
            self._append_runtime_log("info", f"{symbol} 신규 매수 차단: 자동청산 감시 전용", symbol=symbol, strategy_id=strategy_id, meta=self._compact_runtime_meta(status))
            return {
                "executed": False,
                "message": message,
                "status": status,
                "action": action,
                "order_value": 0,
            }

        if action == "HOLD":
            return {
                "executed": False,
                "message": signal.get("reason", "현재 실행할 신호가 없습니다."),
                "status": status,
                "action": action,
                "order_value": 0,
            }

        if runtime.get("risk_status") == "HALT":
            halt_reason = runtime.get("halt_reason", "실행이 차단되었습니다.")
            self._push_state_error(state, halt_reason)
            state["updated_at"] = self._timestamp()
            self._store_state(state)
            self._append_runtime_log("warning", f"{symbol} 주문 차단: {halt_reason}", symbol=symbol, strategy_id=strategy_id, meta=self._compact_runtime_meta(status))
            return {
                "executed": False,
                "message": halt_reason,
                "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                "action": action,
                "order_value": 0,
            }

        if qty <= 0:
            message = "주문 수량이 0주라 실행하지 않습니다."
            self._append_runtime_log("warning", f"{symbol} 주문 보류: 수량 0", symbol=symbol, strategy_id=strategy_id, meta=self._compact_runtime_meta(status))
            return {
                "executed": False,
                "message": message,
                "status": status,
                "action": action,
                "order_value": 0,
            }

        # Last checks before anything reaches the broker. The exit watch's
        # fast path builds its own status without _guardrails, so a rejected
        # sell was re-sent on every tick (114800, 11-16: 34x in 20-30 s steps).
        pre_send_block = ""
        if isinstance(precomputed_status, dict):
            pre_send_block = self._order_failure_cooldown_issue(latest_state, action) \
                or self._order_failure_cooldown_issue(state, action)
        if not pre_send_block and str(action).startswith("BUY"):
            pre_send_block = self._buy_blocked_today(latest_state) or self._buy_blocked_today(state)
            if pre_send_block:
                pre_send_block = f"KIS가 매매불가 종목으로 거부해 오늘은 매수하지 않습니다 ({pre_send_block[:80]})"
        if not pre_send_block:
            pre_send_block = self._account_halt_issue(action, market)
        if pre_send_block:
            self._append_runtime_log("warning", f"{symbol} 주문 보류: {pre_send_block}", symbol=symbol,
                                     strategy_id=strategy_id, market=market)
            return {"executed": False, "submitted": False, "action": "ORDER_BACKOFF", "status": status,
                    "order_value": 0, "message": pre_send_block}

        order = None
        realized = 0.0
        prev_qty = self._safe_int(state.get("position_qty", 0), 0)
        prev_avg = self._safe_float(state.get("avg_price", 0), 0)
        # auto_exit: the US exit watch and the US auto cycle (no human in the
        # loop). Only their sells take the deep limit and the cancel/replace;
        # the screen's signal button keeps the 1% limit (12-07 review).
        us_auto_exit = bool(auto_exit) and not force and self._is_us_market(market)
        us_exit_sending = False

        try:
            if action == "PRE_SELL_JACKPOT":
                limit_price = self._round_krw_price(self._safe_float(signal.get("pre_sell_price", current_price), current_price))
                order = self._submit_order(self._broker().sell_domestic_order, symbol, qty, price=limit_price, order_type="LIMIT", market=market, side="SELL")
                state["pending_sell_order_no"] = str(order.get("order_no", "") or "")
                state["pending_sell_price"] = limit_price
                state["pending_sell_qty"] = qty
                state["pending_sell_type"] = "JACKPOT"
                state["pending_sell_placed_at"] = self._timestamp()
                state["last_signal"] = action
                state["updated_at"] = self._timestamp()
                self._append_order(
                    state,
                    action,
                    qty,
                    limit_price,
                    order,
                    strategy_id=strategy_id,
                    reason=signal.get("reason", ""),
                    status="ACCEPTED_UNVERIFIED",
                )
                self._store_state(state)
                self._invalidate_kis_cache()
                log_message = f"{symbol} 잭팟 사전예약 매도 등록 | {qty}주 · 지정가 ₩{limit_price:,} | {signal.get('reason', '')}"
                self._log_order_pending(
                    symbol,
                    action,
                    qty,
                    limit_price,
                    order,
                    log_message,
                    strategy_id=strategy_id,
                    runtime=self._compact_runtime_meta(status, {
                        "order_value": round(limit_price * qty, 2),
                        "pending_sell": True,
                    }),
                    name=name or state.get("name", ""),
                    market=market,
                )
                return {
                    "executed": False,
                    "submitted": True,
                    "message": f"{symbol} 잭팟 지정가 매도를 예약했습니다.",
                    "order": order,
                    "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                    "action": action,
                    "order_value": round(limit_price * qty, 2),
                }

            if action.startswith("BUY"):
                if self._is_us_market(market):
                    auto_buy_window = self._us_auto_buy_window()
                    if auto_buy_window.get("ready") is False:
                        message = str(auto_buy_window.get("message", "10:00 KST 전이라 미장 예약매수 대기 중입니다.") or "10:00 KST 전이라 미장 예약매수 대기 중입니다.")
                        self._append_runtime_log(
                            "info",
                            f"{symbol} 예약매수 대기: {message}",
                            symbol=symbol,
                            strategy_id=strategy_id,
                            meta=self._compact_runtime_meta(status, {
                                "scheduled_at": auto_buy_window.get("scheduled_at", "10:00 KST"),
                                "current_time": auto_buy_window.get("current_time", ""),
                            }),
                        )
                        return {
                            "executed": False,
                            "message": message,
                            "status": status,
                            "action": action,
                            "order_value": 0,
                        }
                    exchange = self._us_exchange(symbol)
                    state["us_exchange"] = exchange
                    buying_power = self._broker().get_buying_power_info(symbol=symbol, price=round(current_price, 2), exchange=exchange)
                    max_qty = max(0, self._safe_int(buying_power.get("executable_qty", buying_power.get("broker_qty", buying_power.get("qty", 0))), 0))
                    orderable_amount_usd = self._safe_float(buying_power.get("executable_amount", buying_power.get("broker_amount", buying_power.get("amount", 0))), 0)
                    estimated_amount_usd = max(
                        orderable_amount_usd,
                        self._safe_float(buying_power.get("estimated_amount", buying_power.get("amount", orderable_amount_usd)), orderable_amount_usd),
                    )
                    estimated_qty = max(
                        max_qty,
                        self._safe_int(buying_power.get("estimated_qty", buying_power.get("qty", max_qty)), max_qty),
                    )
                    auto_exchange_usd = self._safe_float(buying_power.get("auto_exchange_usd", 0), 0)
                    auto_exchange_ready = bool(buying_power.get("auto_exchange_ready", False))
                    requested_amount_usd = round(current_price * qty, 2)
                    planning_amount_usd = orderable_amount_usd
                    planning_qty = max_qty
                    if planning_qty <= 0 or planning_amount_usd <= 0 or (requested_amount_usd > 0 and planning_amount_usd + 1e-9 < requested_amount_usd):
                        message = (
                            f"{symbol} 해외 주문가능금액 부족. "
                            f"실주문가능 ${orderable_amount_usd:.2f} / 통합판단 ${planning_amount_usd:.2f} / 가능수량 {planning_qty}주 / 요청 ${requested_amount_usd:.2f}"
                        )
                        if estimated_amount_usd > orderable_amount_usd + 0.01 or auto_exchange_usd > 0.01:
                            message += (
                                f" · 원화 자동환전 추정 포함 가용 ${estimated_amount_usd:.2f} / 환전후반영 ${auto_exchange_usd:.2f}"
                            )
                        self._append_runtime_log(
                            "warning",
                            message,
                            symbol=symbol,
                            strategy_id=strategy_id,
                            meta=self._compact_runtime_meta(status, {
                                "exchange": exchange,
                                "orderable_amount_usd": round(orderable_amount_usd, 2),
                                "estimated_amount_usd": round(estimated_amount_usd, 2),
                                "planning_amount_usd": round(planning_amount_usd, 2),
                                "auto_exchange_usd": round(auto_exchange_usd, 2),
                                "auto_exchange_ready": auto_exchange_ready,
                                "max_qty": max_qty,
                                "estimated_qty": estimated_qty,
                                "planning_qty": planning_qty,
                                "requested_qty": qty,
                                "requested_amount_usd": requested_amount_usd,
                            }),
                        )
                        return {
                            "executed": False,
                            "message": message,
                            "status": status,
                            "action": action,
                            "order_value": 0,
                        }
                    if qty > planning_qty:
                        qty = planning_qty
                        order_value = round(current_price * qty, 2)
                    blocked = self._order_blocked_reason(started_at, action, market)
                    if not blocked and state.get("moc_order_no") and self._safe_int(state.get("position_qty", 0), 0) <= 0:
                        blocked = "이전 장마감 보호(MOC) 매도 체결 확인 전이라 매수하지 않습니다."
                    if blocked:
                        return self._blocked_order_result(blocked, status, action, symbol, market, strategy_id)
                    order = self._submit_order(self._broker().buy_order, symbol, qty, price=self._us_marketable_price(current_price, "BUY"), order_type="MARKET", exchange=exchange, market="US", side="BUY")
                    # 주문 접수와 체결은 다르다. 해외 체결 조회가 없는 동안
                    # 주문 수량 전체를 체결로 간주하면 모의자산이 부풀려진다.
                    fill = {"filled_price": 0, "filled_qty": 0, "status": "ACCEPTED_UNVERIFIED"}
                else:
                    blocked = self._order_blocked_reason(started_at, action, market)
                    if blocked:
                        return self._blocked_order_result(blocked, status, action, symbol, market, strategy_id)
                    order = self._submit_order(self._broker().buy_domestic_order, symbol, qty, price=0, order_type="MARKET", market="KS", side="BUY")
                    fill = self._resolve_domestic_fill(symbol, "BUY", order, fallback_price=current_price, fallback_qty=qty)
                exec_price = self._safe_float(fill.get("filled_price", 0), 0)
                exec_qty = max(0, self._safe_int(fill.get("filled_qty", 0), 0))
                if self._fill_incomplete(fill, exec_qty, exec_price, qty):
                    pending_status = str(fill.get("status", "") or "ACCEPTED_UNVERIFIED").upper()
                    state["pending_buy_order_no"] = str((order or {}).get("order_no", "") or "")
                    state["pending_buy_action"] = action
                    state["pending_buy_qty"] = qty
                    state["pending_buy_price"] = current_price
                    state["pending_buy_placed_at"] = self._timestamp()
                    state["pending_buy_position_before"] = prev_qty
                    state["pending_buy_avg_before"] = round(prev_avg, 4)
                    if action == "BUY1":
                        state["buy1_used"] = True
                    if action == "BUY2":
                        state["buy2_used"] = True
                    state["last_signal"] = f"{action}_PENDING"
                    state["updated_at"] = self._timestamp()
                    self._append_order(state, action, qty, current_price, order, strategy_id=strategy_id,
                                       reason=signal.get("reason", ""), status=pending_status)
                    self._store_state(state)
                    self._invalidate_kis_cache()
                    message = self._pending_order_message(symbol, action, qty, exec_qty)
                    self._log_order_pending(symbol, action, qty, current_price, order, message,
                                            strategy_id=strategy_id,
                                            runtime=self._compact_runtime_meta(status, {"order_value": order_value}),
                                            name=name or state.get("name", ""), market=market)
                    return {
                        "executed": False,
                        "submitted": True,
                        "message": message,
                        "order": order,
                        "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                        "action": action,
                        "order_value": order_value,
                    }
                new_qty = prev_qty + exec_qty
                total_cost = (prev_avg * prev_qty) + (exec_price * exec_qty)
                state["position_qty"] = new_qty
                state["avg_price"] = round((total_cost / new_qty), 4) if new_qty > 0 else 0.0
                if action == "BUY1":
                    state["buy1_used"] = True
                if action == "BUY2":
                    state["buy2_used"] = True
                state["session_date"] = signal.get("session_date", state.get("session_date", ""))
                if not state.get("first_buy_date"):
                    state["first_buy_date"] = self._now().strftime("%Y%m%d")
                state["carried_overnight"] = False
                state["last_signal"] = action
                state["updated_at"] = self._timestamp()
                self._append_order(state, action, qty, current_price, order, strategy_id=strategy_id,
                                   reason=signal.get("reason", ""), status=str(fill.get("status", "FILLED") or "FILLED"),
                                   filled_qty=exec_qty, filled_price=exec_price)
                self._store_state(state)
                self._invalidate_kis_cache()
                actual_price = exec_price
                actual_qty = exec_qty
                actual_order_value = round(actual_price * actual_qty, 2)
                if self._is_us_market(market):
                    log_message = f"{symbol} {action} 실행 | {actual_qty}주 · ${actual_price:.2f} · 체결금액 ${actual_order_value:.2f} | {signal.get('reason', '')}"
                else:
                    log_message = f"{symbol} {action} 실행 | {actual_qty}주 · 체결가 ₩{round(actual_price):,} · 체결금액 ₩{round(actual_order_value):,} | {signal.get('reason', '')}"
                self._log_execution(
                    symbol,
                    action,
                    actual_qty,
                    actual_price,
                    order,
                    log_message,
                    strategy_id=strategy_id,
                    runtime=self._compact_runtime_meta(status, {
                        "order_value": actual_order_value,
                        "realized": 0.0,
                        "post_position_qty": self._safe_int(state.get("position_qty", 0), 0),
                        "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
                    }),
                    name=name or state.get("name", ""),
                    filled_price=actual_price,
                    filled_qty=actual_qty,
                    breakout_meta=breakout_meta,
                )
                return {
                    "executed": True,
                    "message": log_message,
                    "order": order,
                    "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                    "action": action,
                    "order_value": actual_order_value,
                }
            else:
                blocked = self._order_blocked_reason(started_at, action, market)
                if blocked:
                    return self._blocked_order_result(blocked, status, action, symbol, market, strategy_id)
                us_limit_price = 0.0
                us_replaces = ""
                if self._is_us_market(market):
                    if not self._us_moc_release(state, symbol):
                        self._store_state(state)
                        return {"executed": False, "submitted": False, "action": "MOC_CANCEL_PENDING", "status": status,
                                "order_value": 0, "message": f"{symbol} 장마감 보호(MOC) 주문 취소 확인 후 매도합니다."}
                    qty = min(qty, self._safe_int(state.get("position_qty", 0), 0))
                    exchange = self._us_exchange(symbol)
                    us_shallow = False
                    us_button_chain = False   # an exit the signal button started: 1% every round
                    if force or not us_auto_exit:
                        # A forced sell (deleverage, outside the cancel/replace)
                        # or the screen's signal button: 1% under the signal
                        # price. The button's sell is cancelled/replaced like an
                        # automatic exit, but at 1% again (12-07 re-review).
                        us_plan = {"basis": current_price, "replaces": "", "step": 0, "started": "", "shallow": True}
                        us_limit_price = self._us_marketable_price(current_price, "SELL")
                        us_shallow = us_button_chain = not force
                    else:
                        # Automatic exit: deep limit under the current price
                        # (_us_exit_limit_price), deeper with each replacement.
                        us_plan = self._us_exit_replace_basis(state, symbol, current_price)
                        us_limit_price = self._us_exit_limit_price(us_plan["basis"], us_plan["step"])
                        us_button_chain = us_plan["shallow"]
                        if us_button_chain or self._us_exit_shallow(state):
                            # A signal-button exit, or the broker refused a
                            # deep limit's price this session: 1% under the
                            # fresh basis.
                            us_shallow = True
                            us_limit_price = self._us_marketable_price(us_plan["basis"], "SELL")
                    us_replaces = us_plan["replaces"]
                    us_exit_sending = us_auto_exit
                    order = self._submit_order(self._broker().sell_order, symbol, qty, price=us_limit_price, order_type="MARKET", exchange=exchange, market="US", side="SELL")
                    us_exit_sending = False  # sent: a later error is no failed send
                    fill = {"filled_price": 0, "filled_qty": 0, "status": "ACCEPTED_UNVERIFIED"}
                    for marker in self._US_EXIT_REPLACE_MARKER_KEYS:
                        state.pop(marker, None)
                    for marker in ("us_exit_released_at", "us_exit_send_fail_count", "us_exit_send_fail_alerted"):
                        state.pop(marker, None)  # sent: a new run of failures counts from zero
                    if us_replaces:
                        buffer_pct = 1.0 if us_shallow else self._us_exit_buffer_pct(us_plan["step"])
                        capped = not us_shallow and buffer_pct >= self._us_exit_buffer_cap() - 1e-9
                        self._append_runtime_log(
                            "warning" if capped else "info",
                            f"{symbol} {action} 재주문 {us_plan['step']}회차: 취소 확인된 주문 {us_replaces} 대신 {qty}주 · "
                            f"지정가 ${us_limit_price:g} (현재가 기준 ${us_plan['basis']:g} -{buffer_pct:g}%, 판단가 ${current_price:g})"
                            + (" · 상한 버퍼 도달: 체결될 때까지 새 시세 기준 같은 깊이로 계속 다시 냅니다" if capped else ""),
                            symbol=symbol, strategy_id=strategy_id, market="US", dedup_sec=0)
                else:
                    order = self._submit_order(self._broker().sell_domestic_order, symbol, qty, price=0, order_type="MARKET", market="KS", side="SELL")
                    fill = self._resolve_domestic_fill(symbol, "SELL", order, fallback_price=current_price, fallback_qty=qty)
                exec_price = self._safe_float(fill.get("filled_price", 0), 0)
                exec_qty = max(0, self._safe_int(fill.get("filled_qty", 0), 0))
                if self._fill_incomplete(fill, exec_qty, exec_price, qty):
                    pending_status = str(fill.get("status", "") or "ACCEPTED_UNVERIFIED").upper()
                    state["pending_sell_order_no"] = str((order or {}).get("order_no", "") or "")
                    state["pending_sell_price"] = current_price
                    state["pending_sell_qty"] = qty
                    state["pending_sell_type"] = action
                    state["pending_sell_placed_at"] = self._timestamp()
                    state["pending_sell_position_before"] = prev_qty
                    # The balance sync may zero avg_price before the fill is
                    # confirmed; book the realized P&L against this entry.
                    state["pending_sell_entry_avg"] = round(prev_avg, 4)
                    if self._is_us_market(market):
                        # Per-order fields of an earlier order never apply to this one.
                        for stale in ("pending_sell_forced", "pending_sell_replaces", "pending_sell_below_limit_since",
                                      "pending_sell_cancel_requested_order", "pending_sell_cancel_requested_at",
                                      "pending_sell_cancel_attempts", "pending_sell_cancel_error",
                                      "pending_sell_cancel_seen_at", "pending_sell_cancel_seen_filled",
                                      "pending_sell_exit_step", "pending_sell_exit_started_at", "pending_sell_auto_exit",
                                      *self._US_EXIT_HOLD_KEYS):
                            state.pop(stale, None)
                        # The limit actually sent, for the exit watch's
                        # cancel/replace check (_us_exit_replace_check).
                        state["pending_sell_limit_price"] = us_limit_price
                        if force:
                            state["pending_sell_forced"] = True
                        # False: an exit the screen's signal button started;
                        # its replacements stay at 1% (_us_exit_shallow).
                        state["pending_sell_auto_exit"] = not us_button_chain
                        if not force:
                            # Which step of which exit: the next replacement
                            # goes one deeper (not a button exit); the
                            # unfilled alert counts from the exit's first order.
                            state["pending_sell_exit_step"] = us_plan["step"]
                            state["pending_sell_exit_started_at"] = us_plan["started"] or self._timestamp()
                        if us_replaces:
                            state["pending_sell_replaces"] = us_replaces
                    state["last_signal"] = f"{action}_PENDING"
                    state["updated_at"] = self._timestamp()
                    self._append_order(state, action, qty, current_price, order, strategy_id=strategy_id,
                                       reason=signal.get("reason", ""), status=pending_status)
                    self._store_state(state)
                    self._invalidate_kis_cache()
                    message = self._pending_order_message(symbol, action, qty, exec_qty)
                    self._log_order_pending(symbol, action, qty, current_price, order, message,
                                            strategy_id=strategy_id,
                                            runtime=self._compact_runtime_meta(status, {"order_value": order_value}),
                                            name=name or state.get("name", ""), market=market)
                    return {
                        "executed": False,
                        "submitted": True,
                        "message": message,
                        "order": order,
                        "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                        "action": action,
                        "order_value": order_value,
                    }
                sell_qty = min(prev_qty, exec_qty)
                realized = (exec_price - prev_avg) * sell_qty if prev_avg > 0 else 0.0
                self._book_realized(state, realized)
                new_qty = max(0, prev_qty - sell_qty)
                state["position_qty"] = new_qty
                state["last_exit_price"] = round(exec_price, 4) if exec_price > 0 else 0.0
                self._mark_exit_watch(state, reason=signal.get("reason", ""), action=action, order_no=order.get("order_no", ""))
                if new_qty <= 0:
                    state["avg_price"] = 0.0
                    state["buy1_used"] = False
                    state["buy2_used"] = False
                    state["first_buy_date"] = ""
                    state["carried_overnight"] = False
                    self._clear_pending_sell(state)
                else:
                    if action == "SELL_PARTIAL":
                        state["buy1_used"] = True  # 1차 익절 완료 표시 (재진입 방지)
                state["last_signal"] = action
                state["updated_at"] = self._timestamp()
                self._append_order(state, action, qty, current_price, order, strategy_id=strategy_id,
                                   reason=signal.get("reason", ""), status=str(fill.get("status", "FILLED") or "FILLED"),
                                   filled_qty=exec_qty, filled_price=exec_price)
                if action.startswith("SELL") and prev_avg > 0:
                    # What this sell booked; later fill evidence books the rest.
                    state["orders"][-1].update(entry_avg=round(prev_avg, 4), booked_qty=sell_qty,
                                               booked_price=round(exec_price, 4))
                self._store_state(state)
                self._invalidate_kis_cache()

                actual_price = exec_price if 'exec_price' in locals() else current_price
                actual_qty = exec_qty if 'exec_qty' in locals() else qty
                actual_order_value = round(actual_price * actual_qty, 2)
                if self._is_us_market(market):
                    # KIS 미국 수수료: 0.25% 매수/매도 + SEC fee $8/million (매도)
                    fee_buy_usd = round(actual_price * actual_qty * 0.0025, 4)
                    sec_fee_usd = round(actual_price * actual_qty / 1_000_000 * 8.0, 4) if action.startswith("SELL") else 0
                    fee_sell_usd = round(actual_price * actual_qty * 0.0025, 4) if action.startswith("SELL") else 0
                    total_fee_usd = fee_buy_usd + fee_sell_usd + sec_fee_usd
                    if action.startswith("BUY"):
                        log_message = f"{symbol} {action} 실행 | {actual_qty}주 · ${actual_price:.2f} · 체결금액 ${actual_order_value:.2f} | {signal.get('reason', '')}"
                    else:
                        gross_usd = round((actual_price - prev_avg) * actual_qty, 4) if prev_avg > 0 else 0
                        net_usd = gross_usd - total_fee_usd
                        log_message = f"{symbol} {action} 실행 | {actual_qty}주 · ${actual_price:.2f} | 손익 ${gross_usd:+.2f} | 수수료 ${total_fee_usd:.4f} | 순손익 ${net_usd:+.2f} | {signal.get('reason', '')}"
                else:
                    fee_buy = round(prev_avg * actual_qty * self._KR_FEE_RATE) if action.startswith("SELL") else round(actual_price * actual_qty * self._KR_FEE_RATE)
                    fee_sell = round(actual_price * actual_qty * self._kr_sell_fee_rate(symbol, name)) if action.startswith("SELL") else 0
                    if action.startswith("BUY"):
                        log_message = f"{symbol} {action} 실행 | {actual_qty}주 · 체결가 ₩{round(actual_price):,} · 체결금액 ₩{round(actual_order_value):,} | {signal.get('reason', '')}"
                    else:
                        gross = round(realized)
                        net = gross - fee_buy - fee_sell
                        log_message = f"{symbol} {action} 실행 | {actual_qty}주 · 체결가 ₩{round(actual_price):,} | 손익 ₩{gross:+,} | 수수료 ₩{fee_buy + fee_sell:,} | 순손익 ₩{net:+,} | {signal.get('reason', '')}"
                self._log_execution(
                    symbol,
                    action,
                    actual_qty,
                    actual_price,
                    order,
                    log_message,
                    strategy_id=strategy_id,
                    runtime=self._compact_runtime_meta(status, {
                        "order_value": actual_order_value,
                        "realized": round(realized, 2),
                        "post_position_qty": self._safe_int(state.get("position_qty", 0), 0),
                        "post_avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
                    }),
                    name=name or state.get("name", ""),
                    filled_price=actual_price,
                    filled_qty=actual_qty,
                    breakout_meta=breakout_meta,
                )

                return {
                    "executed": True,
                    "message": log_message,
                    "order": order,
                    "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                    "action": action,
                    "order_value": order_value,
                }
        except self.OrderBackoff as backoff:
            # Nothing was sent: another lane took the probe slot meanwhile.
            self._append_runtime_log("warning", f"{symbol} 주문 보류: {backoff}", symbol=symbol,
                                     strategy_id=strategy_id, market=market)
            return {"executed": False, "submitted": False, "action": "ORDER_BACKOFF", "status": status,
                    "order_value": 0, "message": str(backoff)}
        except Exception as e:
            error_message = str(e)
            self._push_state_error(state, error_message)
            # KIS가 주문을 거절한 경우에도 마지막 시도 시각을 남긴다.
            # 체결 주문 목록만으로 쿨다운을 계산하면 동일 신호를 매 사이클마다
            # 재전송하여 초당 거래건수 제한과 중복 주문을 유발한다.
            state["last_order_failure_at"] = self._timestamp()
            state["last_order_failure_action"] = action
            sent_unknown = self._record_buy_sent_unknown(state, market, action, qty, current_price, order, e,
                                                         strategy_id=strategy_id, reason=signal.get("reason", ""))
            rejection = self._order_rejection_kind(error_message)
            us_exit_alert = self._us_exit_send_failed(state, symbol, action, error_message) if us_exit_sending else ""
            if rejection == "symbol" and str(action).startswith("BUY"):
                state["buy_blocked_date"] = self._now().strftime("%Y-%m-%d")
                state["buy_blocked_reason"] = error_message[:200]
            state["updated_at"] = self._timestamp()
            self._store_state(state)
            if rejection == "no_holding" and str(action).startswith("SELL"):
                # 12-02 PAPER 114800: a balance read taken just after our fill
                # still listed the sold shares and was then served from the
                # 120 s cache to every following sell. The next sync reads anew.
                self._invalidate_kis_cache()
            if rejection == "account":
                self._record_account_halt(error_message, market)
                self._append_runtime_log("error", self._account_halt_issue(action, market) or f"계좌 주문 거부: {error_message}",
                                         symbol=symbol, strategy_id=strategy_id, market=market)
            self._log_order_failure(
                symbol,
                action,
                qty,
                current_price,
                error_message,
                strategy_id=strategy_id,
                runtime=self._compact_runtime_meta(status, {
                    "failed_action": action,
                    "order_value": order_value,
                }),
                name=name or state.get("name", ""),
                market=market,
            )
            self._append_runtime_log("error", f"{symbol} 주문 실패: {error_message}", symbol=symbol, strategy_id=strategy_id, meta=self._compact_runtime_meta(status, {"failed_action": action, "order_value": order_value}))
            if us_exit_alert:
                self._notify_owner(us_exit_alert)
            if sent_unknown:
                self._append_runtime_log(
                    "warning",
                    f"{symbol} {action} 응답 불명: 주문이 KIS에 도달했을 수 있어 다시 보내지 않습니다. 요청 {qty:,}주를 엔진 주문 근거로 "
                    "남겨 잔고에 나타나면 단타 보유로 관리합니다. 증권사 주문 내역을 확인하세요.",
                    symbol=symbol, strategy_id=strategy_id, market=market, dedup_sec=0,
                    meta={"failed_action": action, "qty": qty, "status": self._SENT_UNKNOWN})
            return {
                "executed": False,
                "message": error_message,
                "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
                "action": action,
                "order_value": 0,
            }

    def _us_exit_send_failed(self, state, symbol, action, error_message):
        """Book a failed send of an automatic US exit (12-07 order-safety
        review). The retry keeps the existing sell cooldown. A price-looking
        rejection (_us_price_rejection) turns this symbol's automatic exits
        back to the 1% limit for the rest of the session. Returns the owner
        alert to send once the same exit failed _US_EXIT_SEND_FAIL_ALERT times
        in a row ("" otherwise); a sent order resets the count."""
        failures = self._safe_int(state.get("us_exit_send_fail_count", 0), 0) + 1
        state["us_exit_send_fail_count"] = failures
        if state.get("us_exit_replace_order") and state.get("us_exit_released_at"):
            # Still the same exit while its sends fail (12-07 re-review): the
            # _US_EXIT_CHAIN_SEC window runs from the last attempt, so the
            # step and the unfilled-alert clock carry on.
            state["us_exit_released_at"] = self._timestamp()
        price_reject = self._us_price_rejection(error_message)
        if price_reject:
            state["us_exit_price_reject_day"] = self._us_session_date(self._now().replace(tzinfo=None))
            self._log_us_exit_gate("warning", symbol,
                                   f"{symbol} {action} 깊은 지정가가 가격 사유로 거부된 것으로 보여 오늘 이 종목의 자동 청산은 "
                                   f"기준가 -1% 지정가로 다시 냅니다: {str(error_message)[:160]}")
        if failures < self._US_EXIT_SEND_FAIL_ALERT or state.get("us_exit_send_fail_alerted"):
            return ""
        state["us_exit_send_fail_alerted"] = True
        tail = " 가격 사유로 보여 -1% 지정가로 바꿔 다시 냅니다." if price_reject or state.get("us_exit_price_reject_day") else ""
        return (f"{symbol} {action} 청산 매도가 {failures}회 연속 전송에 실패했습니다: {str(error_message)[:160]}."
                f"{tail} 실패 후 대기 시간이 지나면 계속 다시 시도합니다. 증권사 화면을 확인해 주세요.")

    def _record_buy_sent_unknown(self, state, market, action, qty, price, order, error, strategy_id="vrev", reason=""):
        """Leave an order row for a domestic buy that may have reached KIS
        but has no answer we could book (12-05 order-safety review C2).

        Without it a lost answer left no engine evidence, and the filled
        shares were shown as the user's own: no stop-loss on them. Judged
        from kis_api: exc.order_sent (the POST went out; set in
        KisApi._request), or `order` returned (KIS accepted it and a later
        step failed). A KIS rejection is an answer (no order_sent attribute,
        no order) and leaves nothing. Nothing is re-sent or corrected here:
        the row counts as nothing in the rebuild and as its whole quantity in
        _engine_backed_qty, until the balance shows the shares or leaves the
        symbol out long enough to close the lot."""
        if self._is_us_market(market) or not str(action or "").upper().startswith("BUY"):
            return False
        if (order or {}).get("shadow"):
            return False
        if order is None and getattr(error, "order_sent", False) is not True:
            return False
        order_no = str((order or {}).get("order_no", "") or "")
        if order_no and any(self._same_order_no((row or {}).get("order_no"), order_no)
                            for row in list(state.get("orders", []) or [])):
            return False  # its row was written before the error
        self._append_order(state, action, qty, price, order or {}, strategy_id=strategy_id,
                           reason=reason, status=self._SENT_UNKNOWN)
        # Not held as pending_buy_* even with an order number (12-06
        # re-review): the pending gate refuses every order of the symbol,
        # the stop-loss sell included, until a fill query settles it, and
        # the only broker call between the order and its row is the fill
        # query (_resolve_domestic_fill), the one that settles it. As a
        # SENT_UNKNOWN row it keeps the shares under the exit watch and
        # blocks no exit (_sent_unknown_buy_open refuses only a buy).
        return True

    def _sent_unknown_buy_open(self, state):
        """A SENT_UNKNOWN buy of the current lot with nothing held yet: the
        balance has neither shown its shares (adoption) nor left the symbol
        out long enough to close the lot. Another buy could double it."""
        state = state or {}
        if self._safe_int(state.get("position_qty", 0), 0) > 0:
            return False
        flat_at = str(state.get("position_flat_at", "") or "")
        return any(str((row or {}).get("status", "") or "").upper() == self._SENT_UNKNOWN
                   and str((row or {}).get("action", "") or "").upper().startswith("BUY")
                   and not (flat_at and str((row or {}).get("timestamp", "") or "") < flat_at)
                   for row in list(state.get("orders", []) or []))

    def _exit_watch_switch_on(self, target_market):
        """The market's auto switch and its exit-watch switch (OFF = no action)."""
        if self._is_us_market(target_market):
            modern = str(self._config("daytrade_us_exit_watch_enabled", "")).lower()
            legacy = str(self._config("us_daytrade_exit_watch_enabled", "")).lower()
            if modern in ("true", "false"):
                exit_enabled = modern == "true"
            elif legacy in ("true", "false"):
                exit_enabled = legacy == "true"
            else:
                exit_enabled = True
            return self.auto_enabled(market="US") and exit_enabled
        exit_enabled = str(self._config("daytrade_exit_watch_enabled", "true") or "true").lower() == "true"
        return self.auto_enabled(market="KS") and exit_enabled

    def execute_exit_watch(self, requested_seed=0, market="ALL"):
        def _disabled_result(message):
            return {
                "executed": False,
                "executed_count": 0,
                "watched_count": 0,
                "message": message,
                "hard_locked": self._hard_locked(),
                "results": [],
            }

        if self._hard_locked():
            return _disabled_result(self._hard_lock_message())
        if self._feature_enabled() is False:
            return _disabled_result("단타 기능이 관리자 설정에서 비활성화되어 자동청산 감시를 실행하지 않습니다.")

        _market_exit_watch_enabled = self._exit_watch_switch_on

        market_label = str(market or "ALL").upper()
        if market_label in ["ALL", "BOTH", "*"]:
            kr_result = self.kr_execute_exit_watch(requested_seed=requested_seed) if _market_exit_watch_enabled("KS") else _disabled_result("국장 단타 자동청산 감시 비활성")
            us_result = self.us_execute_exit_watch(requested_seed=requested_seed, market="US") if _market_exit_watch_enabled("US") else _disabled_result("미장 단타 자동청산 감시 비활성")
            executed_count = self._safe_int(kr_result.get("executed_count", 0), 0) + self._safe_int(us_result.get("executed_count", 0), 0)
            watched_count = self._safe_int(kr_result.get("watched_count", 0), 0) + self._safe_int(us_result.get("watched_count", 0), 0)
            message = "자동청산 감시 대상이 없습니다."
            if watched_count > 0:
                message = f"자동청산 감시 {watched_count}건 점검 완료"
            if executed_count > 0:
                message = f"자동청산 감시로 {executed_count}건 주문을 실행했습니다."
            return {
                "executed": executed_count > 0,
                "executed_count": executed_count,
                "watched_count": watched_count,
                "message": message,
                "results": (kr_result.get("results", []) or []) + (us_result.get("results", []) or []),
                "markets": {
                    "KS": kr_result,
                    "US": us_result,
                },
            }
        if self._is_us_market(market):
            if _market_exit_watch_enabled(market) is False:
                return _disabled_result("미장 단타 자동청산 감시 비활성")
            return self.us_execute_exit_watch(requested_seed=requested_seed, market=market)
        if _market_exit_watch_enabled("KS") is False:
            return _disabled_result("국장 단타 자동청산 감시 비활성")
        return self.kr_execute_exit_watch(requested_seed=requested_seed)

    def cancel_pending_auto_sells(self, market="ALL", reason=""):
        market_label = str(market or "ALL").upper()
        state_map = self._state_map_for_update()
        changed = False
        cancelled_orders = []
        cleared_symbols = []

        def _matches(target_market):
            if market_label in ["ALL", "BOTH", "*"]:
                return True
            if self._is_us_market(market_label):
                return self._is_us_market(target_market)
            return not self._is_us_market(target_market)

        for key, state in state_map.items():
            if not isinstance(state, dict):
                continue
            target_market = state.get("market", "KS")
            if _matches(target_market) is False:
                continue
            symbol = str(state.get("symbol", "") or "")
            had_pending = bool(state.get("pending_sell_order_no", "") or self._safe_int(state.get("pending_sell_qty", 0), 0) > 0)
            cancelled_for_symbol = []
            if self._is_us_market(target_market) is False and symbol != "":
                for item in self._cancel_open_sell_orders(symbol):
                    payload = {"symbol": symbol, **item}
                    cancelled_orders.append(payload)
                    cancelled_for_symbol.append(payload)
            if had_pending or len(cancelled_for_symbol) > 0:
                self._clear_pending_sell(state)
                state["updated_at"] = self._timestamp()
                if reason:
                    state["last_exit_reason"] = reason
                state_map[key] = state
                changed = True
                if symbol != "":
                    cleared_symbols.append(symbol)

        if changed:
            self._save_state_map(state_map)
            self._invalidate_kis_cache()

        unique_symbols = []
        for symbol in cleared_symbols:
            if symbol not in unique_symbols:
                unique_symbols.append(symbol)

        return {
            "executed": changed or len(cancelled_orders) > 0,
            "cancelled_order_count": len(cancelled_orders),
            "cleared_symbol_count": len(unique_symbols),
            "symbols": unique_symbols,
            "orders": cancelled_orders,
            "message": f"자동 매도 예약 {len(unique_symbols)}개 종목을 정리했습니다." if (changed or len(cancelled_orders) > 0) else "정리할 자동 매도 예약이 없습니다.",
        }

    def _sync_unwatched_domestic_pending(self):
        """Settle domestic pending orders the exit watch loop would skip.

        A partial immediate fill now stays pending until the broker reports
        the final fill. LIVE runs no reconciliation thread, and the balance
        sync zeroes a sold position at once, so a pending sell on a flat
        symbol was never settled (no fill row, no realized P&L, the symbol
        locked by the pending gate). The positions loop also never syncs a
        pending buy, which kept the stop-loss behind PENDING_ORDER. Fill
        queries only: no order, cancel or retry is sent from here.
        """
        try:
            state_map = self._load_state_map()
        except Exception:
            return
        for key, snapshot in list(state_map.items()):
            if self._is_us_market(snapshot.get("market", "KS")):
                continue
            symbol = str(snapshot.get("symbol", "") or "")
            buy_pending = bool(snapshot.get("pending_buy_order_no"))
            orphan_sell = bool(snapshot.get("pending_sell_order_no")) and \
                self._safe_int(snapshot.get("position_qty", 0), 0) <= 0
            if not symbol or not (buy_pending or orphan_sell):
                continue
            try:
                state = self._state_for(symbol, market=snapshot.get("market", "KS"),
                                        strategy_id=snapshot.get("strategy_id", "vrev"))
                market = state.get("market", "KS")
                if state.get("pending_buy_order_no"):
                    self._sync_pending_buy(state, symbol, market)
                if state.get("pending_sell_order_no") and self._safe_int(state.get("position_qty", 0), 0) <= 0:
                    # current_price=0: a resting reservation is never cancelled here.
                    self._sync_pending_sell(state, symbol, market, current_price=0)
                state["updated_at"] = self._timestamp()
                self._store_state(state)
            except Exception as exc:
                try:
                    self._append_runtime_log("warning", f"{symbol} 미체결 주문 확인 실패: {exc}", symbol=symbol, market="KS")
                except Exception:
                    pass

    def _without_unbacked_ledger_holdings(self, positions):
        """The exit watch's KS rows minus those whose managed shares have no
        engine evidence (_unbacked_ledger_holding), judged from the ledger
        alone: with the balance read failing (holdings_ok=False keeps the
        ledger) an unlocked LIVE adoption leftover was stop-lossed (12-05
        review C1). They also leave the gross exposure and the deleverage
        candidates. Engine positions are never dropped here."""
        if not positions:
            return positions
        ledger = self._load_state_map() or {}
        # Read once per pass; only PAPER adoption depends on it.
        permissions = self._sync_lock_permissions() if (_PAPER_MODE and self._adopt_setting()) else None
        kept = []
        for item in positions:
            symbol = item.get("symbol", "")
            market = item.get("market", "KS")
            state = ledger.get(self._state_key(symbol, market))
            own_qty = self._unbacked_ledger_holding(state, permissions=permissions) if isinstance(state, dict) else 0
            if own_qty > 0:
                try:
                    self._append_runtime_log(
                        "warning",
                        f"{symbol} 엔진 주문 근거가 없는 장부 수량 {own_qty:,}주는 자동청산 감시에서 제외합니다 "
                        "(다음 잔고 동기화에서 개인 보유로 분류)",
                        symbol=symbol, market=market, dedup_sec=3600)
                except Exception:
                    pass
                continue
            kept.append(item)
        return kept

    def kr_execute_exit_watch(self, requested_seed=0):
        """활성 포지션에 대해 자동청산 감시 실행 (신규 매수 없음)"""
        if self._hard_locked():
            return {"executed": False, "executed_count": 0, "watched_count": 0, "message": self._hard_lock_message(), "hard_locked": True, "results": []}
        # Do not hammer the paper gateway with impossible market orders after
        # the exchange has closed.  The next in-session heartbeat evaluates the
        # same position and retries the still-valid exit signal.
        if not self._daytrade_market_open("KS"):
            message = "국장 종료 — 다음 장 시작 후 자동청산 감시를 재개합니다."
            self._append_runtime_log("info", message, meta={"market": "KS", "market_closed": True})
            return {
                "executed": False,
                "submitted": False,
                "executed_count": 0,
                "submitted_count": 0,
                "watched_count": 0,
                "market_closed": True,
                "message": message,
                "results": [],
            }
        with self._global_lock("exit_cycle"):
            self._sync_unwatched_domestic_pending()
            positions = [p for p in self.active_positions(use_live_price=False, market_filter="KS") if self.analysis_allowed(p.get('symbol', ''))]
            positions = self._without_unbacked_ledger_holdings(positions)
            results = []
            executed_count = 0
            watched_count = 0
            submitted_count = 0
            for item in positions:
                symbol = item.get("symbol", "")
                if not self.analysis_allowed(symbol):
                    continue
                market = item.get("market", "KS")
                strategy_id = item.get("strategy_id", "vrev")
                state = self._state_for(symbol, market=market, seed=max(self._safe_float(item.get("current_price", 0), 0) * self._safe_int(item.get("position_qty", 0), 0), 1), name=item.get("name", ""), strategy_id=strategy_id)
                has_watch = (
                    self._safe_int(state.get("position_qty", 0), 0) > 0 and
                    self._safe_float(state.get("avg_price", 0), 0) > 0
                )
                if not has_watch:
                    continue
                watched_count += 1
                current_price = max(0.0, self._safe_float(item.get("current_price", 0), 0))
                position_qty = max(0, self._safe_int(state.get("position_qty", 0), 0))
                avg_price = max(0.0, self._safe_float(state.get("avg_price", 0), 0))
                try:
                    profile = self._profile_for(symbol, strategy_id=strategy_id, market=market)
                except (AttributeError, TypeError):
                    # Lightweight strategy stubs used by diagnostics/tests do
                    # not expose the full trainer profile API.
                    profile = {
                        "stop_loss_pct": 1.5,
                        "jackpot_take_profit_pct": 2.0,
                        "jackpot_soft_exit_guard_ratio": 0.995,
                    }
                action = "HOLD"
                reason = "현재 빠른 청산 조건에 해당하지 않습니다."
                order_qty = 0
                risk_exit = False
                pending_order_no = str(state.get("pending_sell_order_no", "") or "")
                if pending_order_no:
                    # Held auto slots never reach _signal_from_state, so this
                    # watch must reconcile the resting order itself (fill,
                    # confirmed cancel, price-drift cancel). Without it a stale
                    # reservation suspended the stop-loss for the whole session.
                    pending_status = self._sync_pending_sell(state, symbol, market, current_price=current_price)
                    # A date change is not broker evidence of an unfilled
                    # expiry. A timeout or missing row may hide a fill; keep
                    # tracking until the historical query confirms its result.
                    state["updated_at"] = self._timestamp()
                    self._store_state(state)
                    pending_order_no = str(state.get("pending_sell_order_no", "") or "")
                    position_qty = max(0, self._safe_int(state.get("position_qty", 0), 0))
                    avg_price = max(0.0, self._safe_float(state.get("avg_price", 0), 0))
                    if position_qty <= 0 or avg_price <= 0:
                        results.append({
                            "symbol": symbol,
                            "market": market,
                            "name": item.get("name", ""),
                            "strategy_id": strategy_id,
                            "executed": False,
                            "message": "기존 매도 주문 체결이 확인되어 감시를 종료합니다." if pending_status == "filled" else "보유 수량이 없어 감시를 종료합니다.",
                            "signal": "HOLD",
                            "current_price": current_price,
                            "watch_active": False,
                        })
                        continue
                close_window = self._is_market_close_approaching(market)
                live_bar = {}
                if strategy_id in ("volume_breakout", "paper_regime_trend", "paper_momentum_ride") or (close_window and strategy_id == "vrev"):
                    try:
                        _session, live_bar = self._latest_snapshot(symbol, market=market)
                    except Exception:
                        live_bar = {}
                    live_bar = live_bar or {}
                # A stale-quote bar keeps the label it had before the refresh
                # failed, so this exit path behaves exactly as it always did.
                live_source = live_bar.get("quote_stale_prev_source", "") if live_bar.get("quote_stale") else live_bar.get("price_source", "")
                if strategy_id in ("volume_breakout", "paper_regime_trend", "paper_momentum_ride") and str(live_source or "").startswith("kis_"):
                    # The balance price can be two minutes old; a 0.8% stop
                    # needs the quote the breakout exit already fetched.
                    current_price = self._safe_float(live_bar.get("close", 0), 0) or current_price
                stop_loss_pct = self._strategy_stop_pct(strategy_id, profile, market)
                jackpot_pct = max(0.0, self._safe_float(profile.get("jackpot_take_profit_pct", 2.0), 2.0))
                jackpot_price = avg_price * (1 + jackpot_pct / 100) if avg_price > 0 else 0
                jackpot_guard = jackpot_price * self._safe_float(profile.get("jackpot_soft_exit_guard_ratio", 0.995), 0.995)
                user_stop_price = self._safe_float(state.get("stop_loss_price", 0), 0)
                user_stop_hit = bool(state.get("stop_loss_enabled", False)) and user_stop_price > 0 and current_price <= user_stop_price
                auto_stop_hit = avg_price > 0 and current_price <= avg_price * (1 - stop_loss_pct / 100)
                breakout_exit = self._volume_breakout_exit(current_price, avg_price, profile, live_bar) if strategy_id == "volume_breakout" else None
                if strategy_id == "paper_regime_trend" and str(symbol) in self._regime_trend_pairs("KS"):
                    breakout_exit = self._regime_trend_exit(symbol, current_price, avg_price, market="KS")
                if strategy_id == "paper_momentum_ride":
                    try:
                        breakout_exit = self._momentum_exit(state, self._momentum_frame(symbol, "KS"), avg_price, "KS")
                    except Exception:
                        breakout_exit = None
                if pending_order_no:
                    if (user_stop_hit or auto_stop_hit) and self._pending_sell_is_reservation(state):
                        # The resting limit locks the shares: request the cancel
                        # now and send the stop once the broker confirms it.
                        self._request_pending_sell_cancel(state, symbol)
                        state["updated_at"] = self._timestamp()
                        self._store_state(state)
                        reason = "손절가 도달 — 기존 예약 매도 취소 확인 후 손절 (중복 매도 방지)"
                    else:
                        reason = f"기존 매도 주문 {pending_order_no} 체결 확인 대기 중"
                elif user_stop_hit:
                    action, order_qty, reason = "SELL_STOP_LOSS", position_qty, "사용자 지정 손절가 확인"
                elif auto_stop_hit:
                    action, order_qty, reason = "SELL_STOP_LOSS", position_qty, f"자동 손절가 확인 (평단가 -{stop_loss_pct}%)"
                elif bool(state.get("manual_sell_enabled", False)) and self._safe_float(state.get("manual_sell_target_price", 0), 0) > 0 and current_price >= self._safe_float(state.get("manual_sell_target_price", 0), 0):
                    action, order_qty, reason = "SELL_MANUAL", position_qty, "사용자 지정 판매가 도달"
                elif strategy_id == "vrev" and jackpot_price > 0 and current_price >= jackpot_price:
                    action, order_qty, reason = "SELL_FULL", position_qty, f"목표 수익 {jackpot_pct}% 달성 전량 청산"
                elif close_window and strategy_id == "vrev":
                    # Close rule (previously unreachable): lock the small profit,
                    # carry only strong closes, clean up the rest before 15:20.
                    close_tp_pct = max(0.0, self._safe_float(profile.get("close_liquidity_take_profit_pct", 0.4), 0.4))
                    carry_policy = self._overnight_carry_policy(state, profile, live_bar, current_price=current_price, avg_price=avg_price, market=market)
                    if close_tp_pct > 0 and current_price >= avg_price * (1 + close_tp_pct / 100):
                        action, order_qty, reason = "SELL_FULL", position_qty, f"장마감 시드 확보 익절 (+{close_tp_pct:.2f}% 기준)"
                    elif carry_policy.get("eligible"):
                        reason = carry_policy.get("reason", "종가 강도 유지로 오버나잇 보유")
                    else:
                        action, order_qty = "SELL_FULL", position_qty
                        reason = f"장마감 약세 정리: {carry_policy.get('reason', '오버나잇 조건 미충족')}"
                        risk_exit = True
                elif close_window and strategy_id == "volume_breakout":
                    action, order_qty, reason = "SELL_FULL", position_qty, "거래량 돌파 장마감 평탄화 (오버나잇 미보유)"
                    risk_exit = True
                elif close_window and strategy_id in ("paper_regime_trend", "paper_momentum_ride"):
                    action, order_qty, reason = "SELL_FULL", position_qty, "방향 추세 장마감 평탄화 (오버나잇 미보유)"
                    risk_exit = True
                elif strategy_id == "vrev" and jackpot_guard > 0 and current_price >= jackpot_guard and self._reservation_rearm_ready(state):
                    action, order_qty, reason = "PRE_SELL_JACKPOT", position_qty, f"잭팟가 ₩{round(jackpot_price):,} 근접 — 사전 지정가 예약 우선"
                elif breakout_exit:
                    # The fast path only knew vrev targets, so breakout slots
                    # could exit solely through the stop-loss.
                    action, order_qty, reason = breakout_exit["action"], position_qty, breakout_exit["reason"]
                    risk_exit = bool(breakout_exit.get("risk_exit"))
                elif str(state.get("last_signal", "") or "").startswith("SELL"):
                    action, order_qty, reason = str(state.get("last_signal")), position_qty, "직전 유효 매도 신호를 빠른 청산 경로에서 재확인"
                signal = {
                    "action": action,
                    "reason": reason,
                    "order_qty": order_qty,
                    "current_price": current_price,
                    "position_qty": position_qty,
                    "avg_price": avg_price,
                    "pre_sell_price": round(jackpot_price) if action == "PRE_SELL_JACKPOT" else 0,
                    "price_source": "kis_broker_balance",
                    "strategy_id": strategy_id,
                    "risk_exit": risk_exit,
                    "close_window": close_window,
                }
                fast_status = {
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "state": state,
                    "signal": signal,
                    "profile": profile,
                    "runtime": {"mode": "paper", "risk_status": "SAFE", "issues": [], "warnings": [], "connection": self.check_kis_connection(), "portfolio": {}, "daily_loss": {}},
                }
                outcome = self.execute_live(
                    symbol,
                    market=market,
                    seed=max(self._safe_float(item.get("current_price", 0), 0) * self._safe_int(item.get("position_qty", 0), 0), self._safe_float(requested_seed, 0), 1),
                    name=item.get("name", ""),
                    strategy_id=strategy_id,
                    force=False,
                    allow_buy=False,
                    sync_broker=False,
                    current_price_override=current_price,
                    precomputed_status=fast_status,
                )
                if outcome.get("executed"):
                    executed_count += 1
                if outcome.get("submitted"):
                    submitted_count += 1
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "executed": bool(outcome.get("executed", False)),
                    "message": outcome.get("message", ""),
                    "signal": outcome.get("status", {}).get("signal", {}).get("action", "HOLD"),
                    "current_price": self._safe_float(item.get("current_price", 0), 0),
                    "watch_active": True,
                })

                # One sell submission per heartbeat. This keeps the mock KIS
                # gateway below its order-rate ceiling and lets the next broker
                # reconciliation confirm the fill before another reduction.
                if outcome.get("executed") or outcome.get("submitted"):
                    break

            gross_exposure = sum(
                max(0.0, self._safe_float(item.get("current_price", 0), 0))
                * max(0, self._safe_int(item.get("position_qty", 0), 0))
                for item in positions
            )
            budget = self.shared_budget_status(
                requested_seed=requested_seed,
                market="KS",
                use_cache_only=True,
            )
            # Net assets are the account's equity (cash + holdings). The day-trade
            # seed is not: on a cache-only read with a cold balance cache it
            # collapses to the positions' cost, so any gain above cost read as
            # "over-exposure" and force-sold a winner (10-16, 233740: exposure
            # 32.2M > "net assets" 31.2M = its cost). Unknown equity never
            # forces a sale.
            net_assets = max(0.0, self._safe_float(budget.get("total_asset_krw", 0), 0))
            if str(budget.get("source", "") or "") == "cache_miss":
                net_assets = 0.0
            max_exposure_ratio = max(0.5, self._safe_float(self._config("daytrade_max_gross_exposure_ratio", "1.0"), 1.0))
            exposure_limit = net_assets * max_exposure_ratio
            excess_exposure = max(0.0, gross_exposure - exposure_limit) if net_assets > 0 else 0.0

            if executed_count == 0 and submitted_count == 0 and excess_exposure > 0:
                deleverage_candidates = []
                for item in positions:
                    symbol = item.get("symbol", "")
                    market = item.get("market", "KS")
                    state = self._state_for(symbol, market=market, seed=requested_seed, name=item.get("name", ""), strategy_id=item.get("strategy_id", "vrev"))
                    if str(state.get("pending_sell_order_no", "") or "") != "":
                        continue
                    qty = max(0, self._safe_int(item.get("position_qty", 0), 0))
                    price = max(0.0, self._safe_float(item.get("current_price", 0), 0))
                    if qty <= 0 or price <= 0:
                        continue
                    deleverage_candidates.append(item)
                deleverage_candidates.sort(
                    key=lambda row: (
                        self._safe_float(row.get("pnl_pct", 0), 0),
                        self._safe_float(row.get("current_price", 0), 0) * self._safe_int(row.get("position_qty", 0), 0),
                    ),
                    reverse=True,
                )
                if deleverage_candidates:
                    item = deleverage_candidates[0]
                    price = max(0.0, self._safe_float(item.get("current_price", 0), 0))
                    held_qty = max(0, self._safe_int(item.get("position_qty", 0), 0))
                    forced_qty = min(held_qty, max(1, int(math.ceil(excess_exposure / price))))
                    outcome = self.execute_live(
                        item.get("symbol", ""),
                        market=item.get("market", "KS"),
                        seed=max(price * held_qty, self._safe_float(requested_seed, 0), 1),
                        name=item.get("name", ""),
                        strategy_id=item.get("strategy_id", "vrev"),
                        force=True,
                        allow_buy=False,
                        sync_broker=False,
                        forced_sell_qty=forced_qty,
                        force_reason=(
                            f"총 주식 노출 ₩{round(gross_exposure):,} > "
                            f"순자산 한도 ₩{round(exposure_limit):,}; 초과 노출 자동 축소"
                        ),
                        current_price_override=price,
                        precomputed_status={
                            "symbol": item.get("symbol", ""),
                            "market": item.get("market", "KS"),
                            "name": item.get("name", ""),
                            "state": state,
                            "signal": {"action": "HOLD", "reason": "과다 노출 축소 검사", "order_qty": 0, "current_price": price, "position_qty": held_qty, "avg_price": self._safe_float(state.get("avg_price", 0), 0), "price_source": "kis_broker_balance", "strategy_id": item.get("strategy_id", "vrev")},
                            "profile": {},
                            "runtime": {"mode": "paper", "risk_status": "SAFE", "issues": [], "warnings": [], "connection": self.check_kis_connection(), "portfolio": {}, "daily_loss": {}},
                        },
                    )
                    if outcome.get("executed"):
                        executed_count += 1
                    if outcome.get("submitted"):
                        submitted_count += 1
                    results.append({
                        "symbol": item.get("symbol", ""),
                        "market": item.get("market", "KS"),
                        "name": item.get("name", ""),
                        "strategy_id": item.get("strategy_id", "vrev"),
                        "executed": bool(outcome.get("executed", False)),
                        "submitted": bool(outcome.get("submitted", False)),
                        "message": outcome.get("message", ""),
                        "signal": outcome.get("action", "SELL_DELEVERAGE"),
                        "current_price": price,
                        "watch_active": True,
                        "forced_deleverage": True,
                    })

            message = "자동청산 감시 대상이 없습니다."
            if watched_count > 0:
                message = f"자동청산 감시 {watched_count}건 점검 완료"
            if executed_count > 0 or submitted_count > 0:
                message = f"자동청산 감시로 {executed_count}건 주문을 실행했습니다."
                if submitted_count > 0 and executed_count == 0:
                    message = f"자동청산 감시로 {submitted_count}건 주문을 접수하고 체결을 확인 중입니다."
            self._append_runtime_log("info", message, meta={"watched_count": watched_count, "executed_count": executed_count, "submitted_count": submitted_count, "gross_exposure": round(gross_exposure, 2), "exposure_limit": round(exposure_limit, 2)})
            return {"executed": executed_count > 0, "submitted": submitted_count > 0, "executed_count": executed_count, "submitted_count": submitted_count, "watched_count": watched_count, "message": message, "gross_exposure": round(gross_exposure, 2), "exposure_limit": round(exposure_limit, 2), "results": results}

    def manual_sell(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev", qty=None):
        if str(symbol).strip().upper() == 'SOXL' or (str(market or '').upper() == 'US' and self._is_infinite_buy_symbol(symbol, market)):
            raise RuntimeError(f'{str(symbol).strip().upper()}은 무한매수 진행 종목이라 단타 매도가 잠겨 있습니다.')
        if self._hard_locked():
            raise Exception(self._hard_lock_message())
        if self._feature_enabled() is False:
            raise Exception("단타 기능이 관리자 설정에서 비활성화되어 수동 단타 매도를 실행하지 않습니다.")
        # The exit watch's lock: its sell and this one never race (12-05 re-review).
        lock = self._global_lock(f"order:{market}:{str(symbol).upper()}")
        if not lock.acquire(blocking=False):
            raise Exception("같은 종목 주문 검증·체결 확인이 진행 중입니다. 잠시 뒤 다시 시도해 주세요.")
        try:
            return self._manual_sell_locked(symbol, market, seed, name, strategy_id, qty)
        finally:
            lock.release()

    def _manual_sell_pending_reason(self, state, symbol):
        """Why a manual sell must wait: an order of the symbol still awaits its
        broker fill or cancel ("" when none). 12-05 re-review: PAPER SMX kept
        stop-loss 0000035699 (159 shares) open, and "선택 종목 모의청산" would
        have sent a second 159-share sell over it. Nothing is cancelled or
        re-sent here; the user decides after checking the order. A pending
        buy does not block it: the sell covers only shares already held, and
        refusing it would leave no way out while a BUY2 rests in a fall."""
        for prefix, label in (("pending_sell", "매도"),):
            order_no = str(state.get(prefix + "_order_no", "") or "").strip()
            if not order_no:
                continue
            kind = str(state.get(prefix + "_type", "") or state.get(prefix + "_action", "") or "").strip()
            qty = self._safe_int(state.get(prefix + "_qty", 0), 0)
            detail = " · ".join(part for part in (kind, f"{qty}주" if qty > 0 else "") if part)
            return (f"{symbol} 기존 {label} 주문 {order_no}{f'({detail})' if detail else ''}의 체결·취소 확인 대기 중이라 "
                    "수동 매도를 내지 않습니다. 증권사 주문 내역에서 체결·취소를 확인한 뒤 다시 시도해 주세요.")
        return ""

    def _manual_sell_locked(self, symbol, market, seed, name, strategy_id, qty):
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        if str(state.get("pending_sell_order_no", "") or "").strip():
            # Look once before refusing: a sell the broker already filled or
            # cancelled is settled here instead of blocking the manual sell
            # (domestic pendings never expire). No current price is passed, so
            # this never requests a cancel; a failed query keeps it pending.
            try:
                outcome = self._sync_pending_sell(state, symbol, market)
            except Exception:
                outcome = "open"
            if outcome in ("filled", "cancelled"):
                self._store_state(state)
        blocked = self._manual_sell_pending_reason(state, symbol)
        if blocked:
            self._append_runtime_log("warning", blocked, symbol=symbol, market=str(market or "KS").upper(), dedup_sec=60)
            raise Exception(blocked)
        position_qty = self._safe_int(state.get("position_qty", 0), 0)
        if position_qty <= 0:
            raise Exception("수동 매도할 보유 수량이 없습니다.")

        sell_qty = position_qty if qty is None else min(position_qty, max(0, self._safe_int(qty, 0)))
        if sell_qty <= 0:
            raise Exception("수동 매도 수량이 올바르지 않습니다.")

        current_price = self._current_price(symbol, market=market, fallback=self._safe_float(state.get("avg_price", 0), 0))
        if self._is_us_market(market):
            if not self._us_moc_release(state, symbol):
                self._store_state(state)
                raise Exception("장마감 보호(MOC) 주문 취소를 확인한 뒤 다시 매도해 주세요.")
            sell_qty = min(sell_qty, self._safe_int(state.get("position_qty", 0), 0))
            exchange = self._us_exchange(symbol)
            order = self._broker().sell_order(symbol, sell_qty, price=self._us_marketable_price(current_price, "SELL"), order_type="MARKET", exchange=exchange)
            if not (order or {}).get("shadow"):
                self._clear_account_halt("US")
            fill = {"filled_price": current_price, "filled_qty": sell_qty, "status": "UNKNOWN"}
            exec_price = self._safe_float(fill.get("filled_price", current_price), current_price)
        else:
            order = self._broker().sell_domestic_order(symbol, sell_qty, price=0, order_type="MARKET")
            if not (order or {}).get("shadow"):
                self._clear_account_halt("KS")
            exec_price = current_price

        prev_avg = self._safe_float(state.get("avg_price", 0), 0)
        new_qty = max(0, position_qty - sell_qty)
        realized = (exec_price - prev_avg) * sell_qty
        self._book_realized(state, realized)
        state["position_qty"] = new_qty
        if new_qty == 0:
            state["avg_price"] = 0.0
            state["buy1_used"] = False
            state["buy2_used"] = False
            state["first_buy_date"] = ""
            state["carried_overnight"] = False
            self._clear_pending_sell(state)
        state["last_signal"] = "SELL_MANUAL_NOW"
        state["last_manual_exit_at"] = self._timestamp()
        state["last_exit_price"] = round(exec_price, 4) if exec_price > 0 else 0.0
        # No fill check here (the US branch assumes one): the order history
        # stays open until the balance stops listing the shares.
        self._mark_exit_watch(state, reason="사용자 즉시 매도를 실행했습니다.", action="SELL_MANUAL_NOW",
                              order_no=order.get("order_no", ""), closed=False)
        state["updated_at"] = self._timestamp()
        self._append_order(state, "SELL_MANUAL_NOW", sell_qty, exec_price, order, strategy_id=strategy_id, reason="사용자 즉시 매도")
        self._store_state(state)
        self._invalidate_kis_cache()
        if self._is_us_market(market):
            _msell_fee = round(exec_price * sell_qty * 0.0025, 4)
            _mbuy_fee = round(prev_avg * sell_qty * 0.0025, 4)
            _sec_fee = round(exec_price * sell_qty / 1_000_000 * 8.0, 4)
            _mgross = round((exec_price - prev_avg) * sell_qty, 4)
            _mnet = _mgross - _msell_fee - _mbuy_fee - _sec_fee
            _m_log = (f"사용자 즉시 매도 [시장가] | "
                f"평단 ${prev_avg:.2f}→매도 ${exec_price:.2f} | "
                f"손익 ${_mgross:+.4f} | 수수료 ${_msell_fee + _mbuy_fee + _sec_fee:.4f} | 순손익 ${_mnet:+.4f}")
        else:
            _msell_fee = round(exec_price * sell_qty * self._kr_sell_fee_rate(symbol, name or state.get("name", "")))
            _mbuy_fee = round(prev_avg * sell_qty * self._KR_FEE_RATE)
            _mgross = round((exec_price - prev_avg) * sell_qty)
            _mnet = _mgross - _msell_fee - _mbuy_fee
            _m_log = (f"사용자 즉시 매도 [시장가] | "
                f"평단 ₩{round(prev_avg):,}→매도 ₩{round(exec_price):,} | "
                f"손익 ₩{_mgross:+,} | 수수료 ₩{_msell_fee + _mbuy_fee:,} | 순손익 ₩{_mnet:+,}")
        self._log_execution(symbol, "SELL_MANUAL_NOW", sell_qty, exec_price, order, _m_log, strategy_id=strategy_id, runtime={"manual": True}, name=name or state.get("name", ""))
        self._append_runtime_log("warning", f"{symbol} 수동 즉시 매도 실행", symbol=symbol, strategy_id=strategy_id, meta={"qty": sell_qty, "price": exec_price})
        return {
            "executed": True,
            "message": f"{symbol} 보유 수량 {sell_qty}주를 즉시 시장가 매도했습니다.",
            "order": order,
            "status": self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id),
        }

    def _invalidate_kis_cache(self):
        """KIS 잔고 캐시 즉시 만료 (실시간 잔고 갱신용)"""
        import sys as _sys
        _CACHE_KEY = "_trading_kis_balance_cache_v2" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        _CACHE_TS_KEY = "_trading_kis_balance_cache_ts" + ((":" + self.struct.live_data_scope) if not _PAPER_MODE else "")
        if hasattr(_sys, _CACHE_KEY):
            delattr(_sys, _CACHE_KEY)
        if hasattr(_sys, _CACHE_TS_KEY):
            delattr(_sys, _CACHE_TS_KEY)

    def period_trade_summary(self, date_from="", date_to="", sync_broker=True, broker_lookback_days=0, include_valuation=True, market=None):
        """
        지정된 기간 동안의 거래 내역을 KIS 증권사 실체결 데이터와 동기화하여 FIFO 방식으로 손익을 집계합니다.
        - KIS API를 통해 해당 기간의 모든 체결 내역을 가져옵니다.
        - 로컬 DB의 거래 로그와 통합하고, KIS 데이터를 기준으로 보정합니다.
        - 모든 거래를 시간순으로 재처리하여 정확한 P&L을 계산합니다.
        - market="KS"/"US": 그 시장의 체결·잔여 포지션·합계만 집계합니다. 12-05 국장
          일지에 SMX 잔여 포지션이 섞이고 달러 손익이 원화 합계에 더해졌습니다.
          None(기본)은 모든 시장으로, 대시보드와 미장 화면(자체 필터)은 그대로입니다.
        """
        market_only = self._market_key(market) if str(market or "").strip() else ""
        today = self._now()
        d_from_str = self._date_compact(date_from) if date_from else today.strftime("%Y%m%d")
        d_to_str = self._date_compact(date_to) if date_to else today.strftime("%Y%m%d")
        
        if d_from_str > d_to_str:
            d_from_str, d_to_str = d_to_str, d_from_str

        # 1. KIS API 체결 동기화는 선택적으로만 수행합니다.
        # 일지 화면은 즉시성이 더 중요하므로 기본 일간 조회에서는 로컬 로그만으로도 렌더링 가능해야 합니다.
        broker_fills = []
        broker_sync_errors = []
        broker_sync_sources = []
        broker_sync_status_by_market = {"KS": False, "US": False}
        broker_trade_profit_rows = []
        broker_trade_profit_totals = {}
        if sync_broker:
            lookback_days = max(0, min(7, self._safe_int(broker_lookback_days, 0)))
            history_from = d_from_str
            if lookback_days > 0:
                history_from = (datetime.datetime.strptime(d_from_str, "%Y%m%d") - datetime.timedelta(days=lookback_days)).strftime("%Y%m%d")
            # A one-market summary skips the other market's history reads.
            try:
                if market_only != "US":
                    domestic_fills = self._broker().get_domestic_fills_by_date(history_from, d_to_str)
                    if domestic_fills:
                        broker_sync_sources.append("domestic")
                    broker_fills.extend(domestic_fills or [])
                    broker_sync_status_by_market["KS"] = True
            except Exception as e:
                broker_sync_errors.append(f"domestic:{str(e)}")
            try:
                if market_only != "KS":
                    overseas_fills = self._broker().get_overseas_fills_by_date(history_from, d_to_str)
                    if overseas_fills:
                        broker_sync_sources.append("overseas")
                    broker_fills.extend(overseas_fills or [])
                    broker_sync_status_by_market["US"] = True
            except Exception as e:
                broker_sync_errors.append(f"overseas:{str(e)}")
            if market_only != "US" and not (_PAPER_MODE and DomesticDaytradeEngine._KIS_PERIOD_PROFIT_UNSUPPORTED):
                try:
                    broker_trade_profit = self._broker().get_domestic_period_trade_profit(d_from_str, d_to_str)
                    broker_trade_profit_rows = list(broker_trade_profit.get("rows", []) or [])
                    broker_trade_profit_totals = dict(broker_trade_profit.get("totals", {}) or {})
                    if broker_trade_profit_rows:
                        broker_sync_sources.append("domestic_profit")
                except Exception as e:
                    error_text = str(e)
                    if _PAPER_MODE and ("없는 서비스 코드" in error_text or "not found" in error_text.lower()):
                        DomesticDaytradeEngine._KIS_PERIOD_PROFIT_UNSUPPORTED = True
                    self._append_runtime_log(
                        "warning",
                        f"거래 일지 KIS 손익 동기화 실패: {error_text}",
                        dedup_sec=21600 if DomesticDaytradeEngine._KIS_PERIOD_PROFIT_UNSUPPORTED else 300,
                    )
            if broker_sync_errors:
                level = "warning" if len(broker_fills) == 0 else "info"
                self._append_runtime_log(
                    level,
                    f"거래 일지 KIS 동기화 일부 실패: {' | '.join(broker_sync_errors)}",
                    dedup_sec=300,
                )

        # 2. 로컬 DB에서 *모든* 단타 거래 로그 조회 (이월된 매수 포지션 계산용)
        log_db = self.struct.db("trade_log")
        try:
            all_local_logs = log_db.rows(event_type__startswith="DT_", orderby="created", order="ASC", dump=20000)
        except Exception:
            all_local_logs = []

        # 3. KIS 데이터와 로컬 데이터를 통합 및 정제
        all_trades = {}
        symbol_market_map = {}
        broker_orders = []
        
        # 로컬 로그를 먼저 추가 (참고 정보용)
        for row in all_local_logs:
            order_no = str(row.get("order_no", "") or "")
            action = self._normalize_trade_action(row.get("action", ""))
            created_str = str(row.get("created", "") or "")
            created_compact = created_str[:10].replace("-", "")
            event_type = str(row.get("event_type", "") or "")
            symbol = str(row.get("symbol", "") or "")
            market = self._market_from_event_type(event_type, symbol)
            market_key = "US" if self._is_us_market(market) else "KS"
            if (
                sync_broker
                and action in ["BUY", "SELL"]
                and d_from_str <= created_compact <= d_to_str
                and broker_sync_status_by_market.get(market_key, False)
            ):
                continue
            merge_key = self._trade_merge_key(order_no, row.get("symbol", ""), action, created_str, fallback=f"local_{row.get('id')}")

            _event_type = event_type
            _symbol = symbol
            all_trades[merge_key] = {
                "id": row.get("id"),
                "order_no": str(row.get("order_no", "") or ""),
                "symbol": _symbol,
                "market": self._market_from_event_type(_event_type, _symbol),
                "name": str(row.get("name", "") or ""),
                "action": action,
                "filled_price": self._safe_float(row.get("filled_price", 0)),
                "filled_qty": self._safe_int(row.get("filled_qty", 0)),
                "created_str": created_str,
                "source": "local",
                "message": row.get("message", ""),
                "event_type": _event_type,
            }
            if _symbol:
                symbol_market_map[_symbol] = all_trades[merge_key]["market"]

        # KIS 체결 내역으로 덮어쓰기 및 추가
        for fill in broker_fills:
            order_no = str(fill.get("order_no", "") or "")
            if not order_no:
                continue

            created_str = f"{fill.get('order_date', '')[:4]}-{fill.get('order_date', '')[4:6]}-{fill.get('order_date', '')[6:8]} {fill.get('order_time', '')[:2]}:{fill.get('order_time', '')[2:4]}:{fill.get('order_time', '')[4:6]}"
            action = self._normalize_trade_action(fill.get("side", ""))
            symbol = str(fill.get("symbol", "") or "")
            fill_market = self._market_key(fill.get("market", ""), symbol)
            filled_qty = self._safe_int(fill.get("filled_qty", 0))

            if d_from_str <= created_str[:10].replace("-", "") <= d_to_str:
                broker_orders.append({
                    "order_no": order_no,
                    "symbol": symbol,
                    "market": fill_market,
                    "exchange": str(fill.get("exchange", "") or ""),
                    "name": str(fill.get("name", "") or "") or self.strategy.symbol_name(symbol),
                    "action": action,
                    "status": str(fill.get("status", "") or ""),
                    "ord_qty": self._safe_int(fill.get("ord_qty", 0)),
                    "filled_qty": filled_qty,
                    "filled_price": self._safe_float(fill.get("filled_price", 0)),
                    "created": created_str,
                    "source": "kis_api",
                })

            if filled_qty <= 0:
                stale_keys = [
                    key for key, value in list(all_trades.items())
                    if value.get("source") == "local"
                    and str(value.get("order_no", "") or "") == order_no
                    and str(value.get("symbol", "") or "") == symbol
                    and self._normalize_trade_action(value.get("action", "")) == action
                ]
                for stale_key in stale_keys:
                    del all_trades[stale_key]
                continue

            merge_key = self._trade_merge_key(order_no, fill.get("symbol", ""), action, created_str)

            existing_event = all_trades.get(merge_key, {}).get("event_type", self._dt_event_type(action=action, market=fill_market, symbol=symbol))
            all_trades[merge_key] = {
                "id": all_trades.get(merge_key, {}).get("id", f"kis_{order_no}"),
                "order_no": order_no,
                "symbol": symbol,
                "market": fill_market,
                "name": str(fill.get("name", "") or "") or self.strategy.symbol_name(symbol),
                "action": action,
                "filled_price": self._safe_float(fill.get("filled_price", 0)),
                "filled_qty": filled_qty,
                "created_str": created_str,
                "source": "kis",
                "message": all_trades.get(merge_key, {}).get("message", "KIS 증권사 동기화"),
                "event_type": existing_event,
            }
            if symbol:
                symbol_market_map[symbol] = fill_market

        # 통합된 거래 목록을 시간순으로 정렬
        sorted_trades = sorted(all_trades.values(), key=lambda x: x["created_str"])
        if market_only:
            # Logs, carry-overs, remaining positions and totals all come from
            # these rows; a symbol trades in one market only.
            sorted_trades = [row for row in sorted_trades
                             if self._market_key(row.get("market", ""), row.get("symbol", "")) == market_only]
            broker_orders = [row for row in broker_orders
                             if self._market_key(row.get("market", ""), row.get("symbol", "")) == market_only]

        # 4. 손익 재계산
        buy_queues = {}
        ks_books = {}
        logs = []

        def _journal_buy_rate(symbol, market):
            profile = self._profile_for(symbol, market=market)
            if self._is_us_market(market):
                return self._safe_float(profile.get("commission_bps", 25.0), 25.0) / 10000.0
            return self._safe_float(profile.get("commission_bps", 1.5), 1.5) / 10000.0

        def _journal_sell_rate(symbol, market):
            profile = self._profile_for(symbol, market=market)
            if self._is_us_market(market):
                return self._safe_float(profile.get("sell_commission_bps", profile.get("commission_bps", 25.0)), 25.0) / 10000.0
            commission_bps = self._safe_float(profile.get("commission_bps", 1.5), 1.5)
            tax_bps = 0.0 if self._kr_sell_tax_exempt(symbol) else self._safe_float(profile.get("sell_tax_bps", 18.0), 18.0)
            return (commission_bps + tax_bps) / 10000.0

        def _journal_fee(notional, symbol, market, is_sell=False):
            amount = self._safe_float(notional, 0)
            if amount <= 0:
                return 0
            if self._is_us_market(market):
                profile = self._profile_for(symbol, market=market)
                commission_rate = _journal_sell_rate(symbol, market) if is_sell else _journal_buy_rate(symbol, market)
                fee = amount * commission_rate
                if is_sell:
                    fee += amount / 1_000_000.0 * self._safe_float(profile.get("sec_fee_per_million_usd", 8.0), 8.0)
                return round(fee, 4)
            rate = _journal_sell_rate(symbol, market) if is_sell else _journal_buy_rate(symbol, market)
            return round(amount * rate)

        def _included_buy_fee(cost_amount, symbol, market):
            cost_amount = self._safe_float(cost_amount, 0)
            if cost_amount <= 0:
                return 0
            rate = _journal_buy_rate(symbol, market)
            if rate <= 0:
                return 0
            gross = cost_amount / (1.0 + rate)
            fee = cost_amount - gross
            return round(fee, 4) if self._is_us_market(market) else round(fee)

        for row in sorted_trades:
            created_str = row["created_str"]
            created_date = created_str[:10]
            
            action = row["action"]
            symbol = row["symbol"]
            market = str(row.get("market", "") or self._market_from_event_type(row.get("event_type", ""), symbol))

            if not symbol:
                continue

            filled_price = row["filled_price"]
            filled_qty = row["filled_qty"]

            if filled_qty <= 0 or filled_price <= 0:
                continue

            pnl_gross = pnl_net = avg_buy_price = matched_qty = carry_over_qty = 0
            matched_buy_amount = 0.0
            carry_over_buy_amount = 0.0
            buy_lots = []
            buy_fee_component = 0.0

            if action == "BUY":
                if self._is_us_market(market):
                    if symbol not in buy_queues:
                        buy_queues[symbol] = []
                    buy_queues[symbol].append({
                        "price": filled_price, "qty": filled_qty, "created": created_str,
                        "order_no": row["order_no"],
                    })
                else:
                    buy_fee_component = _journal_fee(filled_price * filled_qty, symbol, market, is_sell=False)
                    book = ks_books.setdefault(symbol, {
                        "qty": 0,
                        "cost": 0.0,
                        "carry_qty": 0,
                        "selected_qty": 0,
                        "last_created": created_str,
                    })
                    book["qty"] += filled_qty
                    book["cost"] += (filled_price * filled_qty) + buy_fee_component
                    if created_date.replace("-", "") < d_from_str:
                        book["carry_qty"] += filled_qty
                    else:
                        book["selected_qty"] += filled_qty
                    book["last_created"] = created_str
            elif action == "SELL":
                if self._is_us_market(market):
                    queue = buy_queues.get(symbol, [])
                    remaining_sell_qty = filled_qty
                    total_cost = 0.0

                    temp_processed_queue = []
                    for buy_lot in queue:
                        if remaining_sell_qty <= 0:
                            temp_processed_queue.append(buy_lot)
                            continue

                        buy_price = self._safe_float(buy_lot.get("price", 0))
                        buy_qty = self._safe_int(buy_lot.get("qty", 0))
                        take = min(remaining_sell_qty, buy_qty)

                        total_cost += buy_price * take
                        matched_qty += take
                        remaining_sell_qty -= take

                        buy_lot_created_date = buy_lot.get("created", "")[:10]
                        if buy_lot_created_date != created_date:
                            carry_over_qty += take
                            carry_over_buy_amount += buy_price * take

                        buy_lots.append({
                            "created": buy_lot.get("created", ""), "qty": take, "price": round(buy_price, 4),
                            "order_no": buy_lot.get("order_no", ""),
                        })

                        buy_lot["qty"] -= take
                        if buy_lot["qty"] > 0:
                            temp_processed_queue.append(buy_lot)

                    buy_queues[symbol] = temp_processed_queue

                    matched_buy_amount = total_cost
                    if matched_qty > 0:
                        avg_buy_price = round(total_cost / matched_qty, 4)
                        sell_amount = filled_price * matched_qty
                        sell_fee = _journal_fee(sell_amount, symbol, market, is_sell=True)
                        buy_fee_component = _included_buy_fee(total_cost, symbol, market)
                        pnl_gross = round(sell_amount - total_cost, 4)
                        pnl_net = round(pnl_gross - sell_fee, 4)
                else:
                    book = ks_books.setdefault(symbol, {
                        "qty": 0,
                        "cost": 0.0,
                        "carry_qty": 0,
                        "selected_qty": 0,
                        "last_created": created_str,
                    })
                    qty_before = self._safe_int(book.get("qty", 0), 0)
                    cost_before = self._safe_float(book.get("cost", 0), 0)
                    matched_qty = min(filled_qty, qty_before)
                    if matched_qty > 0 and qty_before > 0 and cost_before > 0:
                        avg_cost = cost_before / qty_before
                        avg_buy_price = round(avg_cost, 4)
                        matched_buy_amount = avg_cost * matched_qty
                        sell_amount = filled_price * matched_qty
                        sell_fee = _journal_fee(sell_amount, symbol, market, is_sell=True)
                        pnl_gross = round(sell_amount - matched_buy_amount)
                        pnl_net = round(pnl_gross - sell_fee)
                        buy_fee_component = _included_buy_fee(matched_buy_amount, symbol, market)

                        carry_qty_before = self._safe_int(book.get("carry_qty", 0), 0)
                        selected_qty_before = self._safe_int(book.get("selected_qty", 0), 0)
                        sold_carry_qty = min(carry_qty_before, int(round(matched_qty * (carry_qty_before / qty_before)))) if qty_before > 0 else 0
                        sold_carry_qty = min(sold_carry_qty, matched_qty)
                        sold_selected_qty = matched_qty - sold_carry_qty
                        if sold_selected_qty > selected_qty_before:
                            overflow = sold_selected_qty - selected_qty_before
                            sold_selected_qty = selected_qty_before
                            sold_carry_qty = min(carry_qty_before, sold_carry_qty + overflow)

                        carry_over_qty = sold_carry_qty
                        carry_over_buy_amount = avg_cost * sold_carry_qty
                        if sold_carry_qty > 0:
                            buy_lots.append({
                                "created": str(d_from_str),
                                "qty": sold_carry_qty,
                                "price": round(avg_cost, 4),
                                "order_no": "avg-carry",
                            })
                        if sold_selected_qty > 0:
                            buy_lots.append({
                                "created": created_str,
                                "qty": sold_selected_qty,
                                "price": round(avg_cost, 4),
                                "order_no": "avg-selected",
                            })

                        book["qty"] = max(0, qty_before - matched_qty)
                        book["cost"] = max(0.0, cost_before - matched_buy_amount)
                        book["carry_qty"] = max(0, carry_qty_before - sold_carry_qty)
                        book["selected_qty"] = max(0, selected_qty_before - sold_selected_qty)
                        book["last_created"] = created_str

            # 5. 조회 기간에 해당하는 로그만 최종 결과에 추가
            if d_from_str <= created_date.replace("-","") <= d_to_str:
                amount = filled_price * filled_qty
                fee = _journal_fee(amount, symbol, market, is_sell=(action == "SELL"))
                name = row["name"] or self.strategy.symbol_name(symbol)
                verification = row["source"]
                verification_status = "verified" if verification == "kis" else "local"
                verification_label = "실체결" if verification == "kis" else "로컬 로그"

                logs.append({
                    "id": row["id"], "symbol": symbol, "market": market, "name": name,
                    "event_type": row["event_type"], "action": action,
                    "order_no": row["order_no"], "filled_price": filled_price, "filled_qty": filled_qty,
                    "amount": round(amount), "fee": fee, "pnl_gross": pnl_gross, "pnl_net": pnl_net,
                    "avg_buy_price": avg_buy_price, "matched_qty": matched_qty,
                    "buy_fee_component": round(buy_fee_component),
                    "matched_buy_amount": round(matched_buy_amount), "carry_over_qty": carry_over_qty,
                    "carry_over_buy_amount": round(carry_over_buy_amount),
                    "buy_lots": buy_lots, "message": row["message"], "created": created_str,
                    "verification": verification,
                    "verification_status": verification_status,
                    "verification_label": verification_label,
                })

        # 6. 최종 요약 집계
        logs.sort(key=lambda x: x["created"], reverse=True)
        for i, log in enumerate(logs):
            log["trade_no"] = len(logs) - i

        trade_count = len(logs)
        buy_count = len([log for log in logs if log["action"] == "BUY"])
        sell_count = len([log for log in logs if log["action"] == "SELL"])
        total_buy_amount = sum(log.get("amount", 0) for log in logs if log["action"] == "BUY")
        total_sell_amount = sum(log.get("amount", 0) for log in logs if log["action"] == "SELL")
        total_carry_over_buy_amount = sum(log.get("carry_over_buy_amount", 0) for log in logs if log["action"] == "SELL")
        
        total_fee = 0
        for log in logs:
            if log["action"] == "BUY":
                total_fee += log["fee"]
            elif log["action"] == "SELL":
                total_fee += log["fee"]
                total_fee += round(log.get("buy_fee_component", 0) or 0)

        total_pnl_gross = sum(log.get("pnl_gross", 0) for log in logs)
        total_pnl_net = sum(log.get("pnl_net", 0) for log in logs)

        range_symbols = set([log.get("symbol", "") for log in logs if log.get("symbol", "")])
        symbol_name_map = {log.get("symbol", ""): log.get("name", "") for log in logs if log.get("symbol", "")}
        selected_is_today = include_valuation and d_to_str == self._now().strftime("%Y%m%d")
        remaining_positions = []
        remaining_qty_total = 0
        remaining_cost_amount = 0.0
        remaining_unrealized_pnl = 0.0

        for sym, queue in buy_queues.items():
            if sym not in range_symbols:
                continue

            position_qty = 0
            total_cost = 0.0
            carry_over_qty = 0
            carry_over_amount = 0.0
            selected_buy_qty = 0
            selected_buy_amount = 0.0
            remaining_lots = []

            for lot in queue:
                lot_qty = self._safe_int(lot.get("qty", 0))
                lot_price = self._safe_float(lot.get("price", 0))
                lot_created = str(lot.get("created", "") or "")
                lot_date = lot_created[:10].replace("-", "")
                if lot_qty <= 0 or lot_price <= 0:
                    continue

                amount = lot_qty * lot_price
                position_qty += lot_qty
                total_cost += amount
                if lot_date < d_from_str:
                    carry_over_qty += lot_qty
                    carry_over_amount += amount
                else:
                    selected_buy_qty += lot_qty
                    selected_buy_amount += amount

                remaining_lots.append({
                    "created": lot_created,
                    "qty": lot_qty,
                    "price": round(lot_price, 4),
                    "order_no": lot.get("order_no", ""),
                })

            if position_qty <= 0:
                continue

            avg_price = (total_cost / position_qty) if position_qty > 0 else 0.0
            current_price = 0.0
            unrealized_pnl = 0.0
            if selected_is_today:
                current_price = self._safe_float(self._current_price(sym, market=symbol_market_map.get(sym, self._market_key(symbol=sym)), fallback=avg_price), avg_price)
                if current_price > 0 and avg_price > 0:
                    unrealized_pnl = (current_price - avg_price) * position_qty

            remaining_qty_total += position_qty
            remaining_cost_amount += total_cost
            remaining_unrealized_pnl += unrealized_pnl
            remaining_positions.append({
                "symbol": sym,
                "name": symbol_name_map.get(sym, self.strategy.symbol_name(sym)),
                "position_qty": position_qty,
                "avg_price": round(avg_price, 4),
                "remaining_amount": round(total_cost),
                "carry_over_qty": carry_over_qty,
                "carry_over_amount": round(carry_over_amount),
                "selected_buy_qty": selected_buy_qty,
                "selected_buy_amount": round(selected_buy_amount),
                "current_price": round(current_price, 4) if current_price > 0 else 0,
                "unrealized_pnl": round(unrealized_pnl),
                "valuation_available": selected_is_today,
                "lots": remaining_lots,
            })

            if sym not in symbol_name_map:
                symbol_name_map[sym] = self.strategy.symbol_name(sym)

        for sym, book in ks_books.items():
            if sym not in range_symbols:
                continue

            position_qty = self._safe_int(book.get("qty", 0), 0)
            total_cost = self._safe_float(book.get("cost", 0), 0)
            carry_over_qty = self._safe_int(book.get("carry_qty", 0), 0)
            selected_buy_qty = self._safe_int(book.get("selected_qty", 0), 0)
            if position_qty <= 0 or total_cost <= 0:
                continue

            avg_price = (total_cost / position_qty) if position_qty > 0 else 0.0
            carry_over_amount = avg_price * carry_over_qty
            selected_buy_amount = avg_price * selected_buy_qty
            current_price = 0.0
            unrealized_pnl = 0.0
            if selected_is_today:
                current_price = self._safe_float(self._current_price(sym, market=symbol_market_map.get(sym, "KS"), fallback=avg_price), avg_price)
                if current_price > 0 and avg_price > 0:
                    unrealized_pnl = (current_price - avg_price) * position_qty

            remaining_lots = []
            if carry_over_qty > 0:
                remaining_lots.append({
                    "created": self._date_display(d_from_str),
                    "qty": carry_over_qty,
                    "price": round(avg_price, 4),
                    "order_no": "avg-carry",
                })
            if selected_buy_qty > 0:
                remaining_lots.append({
                    "created": str(book.get("last_created", "") or self._date_display(d_to_str)),
                    "qty": selected_buy_qty,
                    "price": round(avg_price, 4),
                    "order_no": "avg-selected",
                })

            remaining_qty_total += position_qty
            remaining_cost_amount += total_cost
            remaining_unrealized_pnl += unrealized_pnl
            remaining_positions.append({
                "symbol": sym,
                "name": symbol_name_map.get(sym, self.strategy.symbol_name(sym)),
                "position_qty": position_qty,
                "avg_price": round(avg_price, 4),
                "remaining_amount": round(total_cost),
                "carry_over_qty": carry_over_qty,
                "carry_over_amount": round(carry_over_amount),
                "selected_buy_qty": selected_buy_qty,
                "selected_buy_amount": round(selected_buy_amount),
                "current_price": round(current_price, 4) if current_price > 0 else 0,
                "unrealized_pnl": round(unrealized_pnl),
                "valuation_available": selected_is_today,
                "lots": remaining_lots,
            })

            if sym not in symbol_name_map:
                symbol_name_map[sym] = self.strategy.symbol_name(sym)

        daily_breakdown = {}
        cycle_rows = []
        cycle_counter = {}

        for log in sorted(logs, key=lambda x: x.get("created", "")):
            log_date = str(log.get("created", "") or "")[:10]
            if log_date:
                item = daily_breakdown.get(log_date, {
                    "date": log_date,
                    "trade_count": 0,
                    "buy_count": 0,
                    "sell_count": 0,
                    "total_buy_amount": 0,
                    "total_sell_amount": 0,
                    "total_carry_over_buy_amount": 0,
                    "total_fee": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                })
                item["trade_count"] += 1
                item["total_fee"] += round(log.get("fee", 0) or 0)
                if log.get("action") == "BUY":
                    item["buy_count"] += 1
                    item["total_buy_amount"] += round(log.get("amount", 0) or 0)
                elif log.get("action") == "SELL":
                    item["sell_count"] += 1
                    item["total_sell_amount"] += round(log.get("amount", 0) or 0)
                    item["total_carry_over_buy_amount"] += round(log.get("carry_over_buy_amount", 0) or 0)
                    item["pnl_gross"] += round(log.get("pnl_gross", 0) or 0)
                    item["pnl_net"] += round(log.get("pnl_net", 0) or 0)
                    item["total_fee"] += round(log.get("buy_fee_component", 0) or 0)
                daily_breakdown[log_date] = item

            symbol = str(log.get("symbol", "") or "")
            if symbol == "":
                continue
            if log.get("action") == "SELL" and int(log.get("matched_qty", 0) or 0) > 0:
                cycle_counter[symbol] = cycle_counter.get(symbol, 0) + 1
                cycle_no = cycle_counter[symbol]
                cycle_rows.append({
                    "symbol": symbol,
                    "name": log.get("name", symbol),
                    "cycle_no": cycle_no,
                    "cycle_label": f"사이클 #{cycle_no}",
                    "buy_count": len(log.get("buy_lots", []) or []) or 1,
                    "sell_count": 1,
                    "buy_amount": round(log.get("matched_buy_amount", 0) or 0),
                    "carry_over_buy_amount": round(log.get("carry_over_buy_amount", 0) or 0),
                    "sell_amount": round(log.get("amount", 0) or 0),
                    "total_fee": round((log.get("fee", 0) or 0) + (log.get("buy_fee_component", 0) or 0)),
                    "realized_pnl_gross": round(log.get("pnl_gross", 0) or 0),
                    "realized_pnl_net": round(log.get("pnl_net", 0) or 0),
                    "pnl_gross": round(log.get("pnl_gross", 0) or 0),
                    "pnl_net": round(log.get("pnl_net", 0) or 0),
                    "remaining_qty": 0,
                    "remaining_avg_price": 0,
                })

        for item in sorted(remaining_positions, key=lambda x: (x.get("name", ""), x.get("symbol", ""))):
            symbol = str(item.get("symbol", "") or "")
            if symbol == "":
                continue
            lots = item.get("lots", []) or []
            if len(lots) == 0:
                cycle_counter[symbol] = cycle_counter.get(symbol, 0) + 1
                cycle_no = cycle_counter[symbol]
                cycle_rows.append({
                    "symbol": symbol,
                    "name": item.get("name", symbol),
                    "cycle_no": cycle_no,
                    "cycle_label": f"사이클 #{cycle_no}",
                    "buy_count": 1 if int(item.get("position_qty", 0) or 0) > 0 else 0,
                    "sell_count": 0,
                    "buy_amount": round(item.get("remaining_amount", 0) or 0),
                    "carry_over_buy_amount": round(item.get("carry_over_amount", 0) or 0),
                    "sell_amount": 0,
                    "total_fee": 0,
                    "realized_pnl_gross": 0,
                    "realized_pnl_net": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                    "remaining_qty": item.get("position_qty", 0),
                    "remaining_avg_price": item.get("avg_price", 0),
                })
                continue

            for lot in lots:
                lot_qty = self._safe_int(lot.get("qty", 0), 0)
                lot_price = self._safe_float(lot.get("price", 0), 0)
                if lot_qty <= 0 or lot_price <= 0:
                    continue
                cycle_counter[symbol] = cycle_counter.get(symbol, 0) + 1
                cycle_no = cycle_counter[symbol]
                lot_created = str(lot.get("created", "") or "")
                cycle_rows.append({
                    "symbol": symbol,
                    "name": item.get("name", symbol),
                    "cycle_no": cycle_no,
                    "cycle_label": f"사이클 #{cycle_no}",
                    "buy_count": 1,
                    "sell_count": 0,
                    "buy_amount": round(lot_qty * lot_price),
                    "carry_over_buy_amount": round(lot_qty * lot_price) if lot_created[:10].replace("-", "") < d_from_str else 0,
                    "sell_amount": 0,
                    "total_fee": 0,
                    "realized_pnl_gross": 0,
                    "realized_pnl_net": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                    "remaining_qty": lot_qty,
                    "remaining_avg_price": round(lot_price, 4),
                })

        symbol_summary = sorted(cycle_rows, key=lambda x: (x.get("name", ""), x.get("symbol", ""), x.get("cycle_no", 0)))

        symbol_summary_map = {}

        def _symbol_summary_item(symbol, name="", market=""):
            item = symbol_summary_map.get(symbol)
            if item is None:
                item = {
                    "symbol": symbol,
                    "market": market,
                    "name": name or self.strategy.symbol_name(symbol),
                    "buy_count": 0,
                    "sell_count": 0,
                    "buy_amount": 0,
                    "carry_over_buy_amount": 0,
                    "sell_amount": 0,
                    "total_fee": 0,
                    "realized_pnl_gross": 0,
                    "realized_pnl_net": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                    "remaining_qty": 0,
                    "remaining_avg_price": 0,
                    "remaining_amount": 0,
                    "remaining_unrealized_pnl": 0,
                    "carry_over_remaining_qty": 0,
                    "selected_buy_remaining_qty": 0,
                }
                symbol_summary_map[symbol] = item
            else:
                if market and not item.get("market"):
                    item["market"] = market
                if name and not item.get("name"):
                    item["name"] = name
            return item

        for log in logs:
            symbol = str(log.get("symbol", "") or "")
            if symbol == "":
                continue
            market = str(log.get("market", "") or symbol_market_map.get(symbol, self._market_key(symbol=symbol)))
            item = _symbol_summary_item(symbol, name=log.get("name", ""), market=market)
            amount = round(log.get("amount", 0) or 0)
            fee = round(log.get("fee", 0) or 0)
            buy_fee_component = round(log.get("buy_fee_component", 0) or 0)
            action = str(log.get("action", "") or "")
            if action == "BUY":
                item["buy_count"] += 1
                item["buy_amount"] += amount
                item["total_fee"] += fee
            elif action == "SELL":
                item["sell_count"] += 1
                item["sell_amount"] += amount
                item["carry_over_buy_amount"] += round(log.get("carry_over_buy_amount", 0) or 0)
                item["total_fee"] += fee + buy_fee_component
                item["realized_pnl_gross"] += round(log.get("pnl_gross", 0) or 0)
                item["realized_pnl_net"] += round(log.get("pnl_net", 0) or 0)
                item["pnl_gross"] += round(log.get("pnl_gross", 0) or 0)
                item["pnl_net"] += round(log.get("pnl_net", 0) or 0)

        for item in remaining_positions:
            symbol = str(item.get("symbol", "") or "")
            if symbol == "":
                continue
            market = symbol_market_map.get(symbol, self._market_key(symbol=symbol))
            summary_item = _symbol_summary_item(symbol, name=item.get("name", ""), market=market)
            summary_item["remaining_qty"] = int(item.get("position_qty", 0) or 0)
            summary_item["remaining_avg_price"] = item.get("avg_price", 0)
            summary_item["remaining_amount"] = round(item.get("remaining_amount", 0) or 0)
            summary_item["remaining_unrealized_pnl"] = round(item.get("unrealized_pnl", 0) or 0)
            summary_item["carry_over_remaining_qty"] = int(item.get("carry_over_qty", 0) or 0)
            summary_item["selected_buy_remaining_qty"] = int(item.get("selected_buy_qty", 0) or 0)

        broker_daily_breakdown = {}
        broker_trade_profit_total = None
        broker_trade_profit_cost_total = None
        if broker_trade_profit_rows:
            for row in broker_trade_profit_rows:
                symbol = str(row.get("symbol", "") or "")
                if symbol == "":
                    continue
                item = _symbol_summary_item(symbol, name=row.get("name", ""), market=symbol_market_map.get(symbol, "KS"))
                pnl = round(self._safe_float(row.get("pnl", 0), 0))
                fee_total = round(
                    self._safe_float(row.get("fee", 0), 0)
                    + self._safe_float(row.get("tax", 0), 0)
                    + self._safe_float(row.get("loan_interest", 0), 0)
                )
                item["buy_amount"] = round(self._safe_float(row.get("buy_amount", 0), 0))
                item["sell_amount"] = round(self._safe_float(row.get("sell_amount", 0), 0))
                item["total_fee"] = fee_total
                item["realized_pnl_gross"] = pnl + fee_total
                item["realized_pnl_net"] = pnl
                item["pnl_gross"] = pnl + fee_total
                item["pnl_net"] = pnl
                item["broker_authoritative"] = True

                date_key = str(row.get("date", "") or "")
                if len(date_key) == 8:
                    date_key = f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:8]}"
                if date_key:
                    bucket = broker_daily_breakdown.get(date_key, {
                        "date": date_key,
                        "trade_count": 0,
                        "buy_count": 0,
                        "sell_count": 0,
                        "total_buy_amount": 0,
                        "total_sell_amount": 0,
                        "total_carry_over_buy_amount": 0,
                        "total_fee": 0,
                        "pnl_gross": 0,
                        "pnl_net": 0,
                    })
                    bucket["trade_count"] += 1
                    bucket["buy_count"] += 1 if self._safe_int(row.get("buy_qty", 0), 0) > 0 else 0
                    bucket["sell_count"] += 1 if self._safe_int(row.get("sell_qty", 0), 0) > 0 else 0
                    bucket["total_buy_amount"] += round(self._safe_float(row.get("buy_amount", 0), 0))
                    bucket["total_sell_amount"] += round(self._safe_float(row.get("sell_amount", 0), 0))
                    bucket["total_fee"] += fee_total
                    bucket["pnl_gross"] += pnl + fee_total
                    bucket["pnl_net"] += pnl
                    broker_daily_breakdown[date_key] = bucket

            broker_trade_profit_total = round(self._safe_float(broker_trade_profit_totals.get("pnl", 0), 0))
            broker_trade_profit_cost_total = round(self._safe_float(broker_trade_profit_totals.get("cost_total", 0), 0))

        aggregated_symbol_summary = sorted(symbol_summary_map.values(), key=lambda x: (x.get("name", ""), x.get("symbol", "")))
        if broker_trade_profit_total is not None:
            total_buy_amount = sum(round(item.get("buy_amount", 0) or 0) for item in aggregated_symbol_summary)
            total_sell_amount = sum(round(item.get("sell_amount", 0) or 0) for item in aggregated_symbol_summary)
            total_fee = sum(round(item.get("total_fee", 0) or 0) for item in aggregated_symbol_summary)
            total_pnl_gross = sum(round(item.get("pnl_gross", 0) or 0) for item in aggregated_symbol_summary)
            total_pnl_net = sum(round(item.get("pnl_net", 0) or 0) for item in aggregated_symbol_summary)
            if broker_trade_profit_cost_total is not None:
                total_fee = broker_trade_profit_cost_total
            total_pnl_net = broker_trade_profit_total + sum(
                round(item.get("pnl_net", 0) or 0)
                for item in aggregated_symbol_summary
                if self._is_us_market(item.get("market", ""))
            )
            total_pnl_gross = total_pnl_net + total_fee
        else:
            total_buy_amount = sum(round(item.get("buy_amount", 0) or 0) for item in aggregated_symbol_summary)
            total_sell_amount = sum(round(item.get("sell_amount", 0) or 0) for item in aggregated_symbol_summary)
            total_fee = sum(round(item.get("total_fee", 0) or 0) for item in aggregated_symbol_summary)
            total_pnl_gross = sum(round(item.get("pnl_gross", 0) or 0) for item in aggregated_symbol_summary)
            total_pnl_net = sum(round(item.get("pnl_net", 0) or 0) for item in aggregated_symbol_summary)

        daily_breakdown_result = sorted(
            (broker_daily_breakdown or daily_breakdown).values(),
            key=lambda x: x["date"],
        )

        return {
            "date_from": self._date_display(d_from_str),
            "date_to": self._date_display(d_to_str),
            "market_filter": market_only,
            "trade_count": trade_count,
            "buy_count": buy_count,
            "sell_count": sell_count,
            "total_buy_amount": round(total_buy_amount),
            "total_carry_over_buy_amount": round(total_carry_over_buy_amount),
            "total_sell_amount": round(total_sell_amount),
            "total_fee": round(total_fee),
            "pnl_gross": round(total_pnl_gross),
            "pnl_net": round(total_pnl_net),
            "symbol_summary": aggregated_symbol_summary,
            "cycle_summary": symbol_summary,
            "remaining_positions": sorted(remaining_positions, key=lambda x: (x["name"], x["symbol"])),
            "remaining_position_count": len(remaining_positions),
            "remaining_qty_total": remaining_qty_total,
            "remaining_cost_amount": round(remaining_cost_amount),
            "remaining_unrealized_pnl": round(remaining_unrealized_pnl),
            "valuation_available": selected_is_today,
            "daily_breakdown": daily_breakdown_result,
            "logs": logs,
            "broker_orders": sorted(broker_orders, key=lambda x: x["created"], reverse=True),
            "broker_order_count": len(broker_orders),
            "broker_sync_enabled": bool(sync_broker),
            "broker_sync_ok": bool(sync_broker) and len(broker_sync_errors) == 0,
            "broker_sync_errors": broker_sync_errors,
            "broker_sync_sources": broker_sync_sources,
            "broker_fill_count": len(broker_fills),
            "broker_trade_profit_authoritative": broker_trade_profit_total is not None,
            "broker_trade_profit": round(broker_trade_profit_total) if broker_trade_profit_total is not None else None,
            "broker_trade_profit_cost_total": round(broker_trade_profit_cost_total) if broker_trade_profit_cost_total is not None else None,
            "verified_count": len([l for l in logs if l["verification"] == "kis"]),
            "recovered_count": 0,
            "unverified_count": len([l for l in logs if l["verification"] == "local"]),
            "excluded_recovery_count": 0,
            "excluded_recovery_logs": [],
            "verification_summary": {
                "kis": len([l for l in logs if l["verification"] == "kis"]),
                "local": len([l for l in logs if l["verification"] == "local"]),
                "total": len(logs)
            },
        }

    def _daily_trade_summary_local_fast(self, session_date=""):
        today = self._date_compact(session_date) if session_date else self._now().strftime("%Y%m%d")
        day_prefix = f"{today[:4]}-{today[4:6]}-{today[6:8]}"
        log_db = self.struct.db("trade_log")
        try:
            recent_rows = log_db.rows(event_type__startswith="DT_", orderby="created", order="DESC", dump=500)
        except Exception:
            recent_rows = []

        selected_rows = []
        for row in recent_rows:
            created = str(row.get("created", "") or "")
            if created.startswith(day_prefix):
                selected_rows.append(row)
        selected_rows.reverse()

        logs = []
        symbol_summary = {}
        total_buy_amount = 0.0
        total_sell_amount = 0.0
        total_fee = 0.0

        for row in selected_rows:
            symbol = str(row.get("symbol", "") or "")
            event_type = str(row.get("event_type", "") or "")
            market = self._market_from_event_type(event_type, symbol)
            action = self._normalize_trade_action(row.get("action", ""))
            filled_price = self._safe_float(row.get("filled_price", 0), 0)
            filled_qty = self._safe_int(row.get("filled_qty", 0), 0)
            if not symbol or filled_price <= 0 or filled_qty <= 0 or action not in ["BUY", "SELL"]:
                continue

            amount = round(filled_price * filled_qty)
            created = str(row.get("created", "") or "")
            name = str(row.get("name", "") or "") or self.strategy.symbol_name(symbol)
            fee = round(amount * (self._KR_FEE_RATE if action == "BUY" else self._kr_sell_fee_rate(symbol, name)))

            logs.append({
                "id": row.get("id"),
                "symbol": symbol,
                "market": market,
                "name": name,
                "event_type": event_type,
                "action": action,
                "order_no": str(row.get("order_no", "") or ""),
                "filled_price": filled_price,
                "filled_qty": filled_qty,
                "amount": amount,
                "fee": fee,
                "pnl_gross": 0,
                "pnl_net": 0,
                "avg_buy_price": 0,
                "matched_qty": 0,
                "matched_buy_amount": 0,
                "carry_over_qty": 0,
                "carry_over_buy_amount": 0,
                "buy_lots": [],
                "message": row.get("message", ""),
                "created": created,
                "verification": "local",
                "verification_status": "local",
                "verification_label": "로컬 로그",
            })

            if symbol not in symbol_summary:
                symbol_summary[symbol] = {
                    "symbol": symbol,
                    "name": name,
                    "buy_count": 0,
                    "sell_count": 0,
                    "buy_amount": 0,
                    "carry_over_buy_amount": 0,
                    "sell_amount": 0,
                    "total_fee": 0,
                    "realized_pnl_gross": 0,
                    "realized_pnl_net": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                }

            symbol_summary[symbol]["total_fee"] += fee
            total_fee += fee
            if action == "BUY":
                symbol_summary[symbol]["buy_count"] += 1
                symbol_summary[symbol]["buy_amount"] += amount
                total_buy_amount += amount
            else:
                symbol_summary[symbol]["sell_count"] += 1
                symbol_summary[symbol]["sell_amount"] += amount
                total_sell_amount += amount

        state_map = self._load_state_map()
        remaining_positions = []
        remaining_qty_total = 0
        remaining_cost_amount = 0.0
        total_realized_profit = 0.0

        for state in (state_map or {}).values():
            state = state or {}
            symbol = str(state.get("symbol", "") or "")
            if not symbol:
                continue
            session_day = str(state.get("session_date", "") or "").replace("-", "")
            qty = self._safe_int(state.get("position_qty", 0), 0)
            avg_price = self._safe_float(state.get("avg_price", 0), 0)
            name = state.get("name", self.strategy.symbol_name(symbol))
            realized_profit = self._safe_float(state.get("realized_profit", 0), 0)

            if session_day == today:
                total_realized_profit += realized_profit
                if symbol not in symbol_summary:
                    symbol_summary[symbol] = {
                        "symbol": symbol,
                        "name": name,
                        "buy_count": 0,
                        "sell_count": 0,
                        "buy_amount": 0,
                        "carry_over_buy_amount": 0,
                        "sell_amount": 0,
                        "total_fee": 0,
                        "realized_pnl_gross": 0,
                        "realized_pnl_net": 0,
                        "pnl_gross": 0,
                        "pnl_net": 0,
                    }
                symbol_summary[symbol]["realized_pnl_gross"] = round(realized_profit)
                symbol_summary[symbol]["realized_pnl_net"] = round(realized_profit)
                symbol_summary[symbol]["pnl_gross"] = round(realized_profit)
                symbol_summary[symbol]["pnl_net"] = round(realized_profit)

            if qty <= 0:
                continue

            remaining_amount = round(avg_price * qty)
            remaining_qty_total += qty
            remaining_cost_amount += remaining_amount
            remaining_positions.append({
                "symbol": symbol,
                "name": name,
                "position_qty": qty,
                "avg_price": round(avg_price, 4),
                "remaining_amount": remaining_amount,
                "carry_over_qty": qty if session_day != today else 0,
                "carry_over_amount": remaining_amount if session_day != today else 0,
                "selected_buy_qty": qty if session_day == today else 0,
                "selected_buy_amount": remaining_amount if session_day == today else 0,
                "current_price": 0,
                "unrealized_pnl": 0,
                "valuation_available": False,
                "lots": [],
            })

            if symbol not in symbol_summary:
                symbol_summary[symbol] = {
                    "symbol": symbol,
                    "name": name,
                    "buy_count": 0,
                    "sell_count": 0,
                    "buy_amount": 0,
                    "carry_over_buy_amount": 0,
                    "sell_amount": 0,
                    "total_fee": 0,
                    "realized_pnl_gross": 0,
                    "realized_pnl_net": 0,
                    "pnl_gross": 0,
                    "pnl_net": 0,
                }
            symbol_summary[symbol]["remaining_qty"] = qty
            symbol_summary[symbol]["remaining_avg_price"] = round(avg_price, 4)
            symbol_summary[symbol]["remaining_amount"] = remaining_amount
            symbol_summary[symbol]["remaining_unrealized_pnl"] = 0
            symbol_summary[symbol]["carry_over_remaining_qty"] = qty if session_day != today else 0
            symbol_summary[symbol]["selected_buy_remaining_qty"] = qty if session_day == today else 0

        logs.sort(key=lambda x: x.get("created", ""), reverse=True)
        for i, log in enumerate(logs):
            log["trade_no"] = len(logs) - i

        return {
            "date_from": self._date_display(today),
            "date_to": self._date_display(today),
            "trade_count": len(logs),
            "buy_count": len([log for log in logs if log.get("action") == "BUY"]),
            "sell_count": len([log for log in logs if log.get("action") == "SELL"]),
            "total_buy_amount": round(total_buy_amount),
            "total_carry_over_buy_amount": 0,
            "total_sell_amount": round(total_sell_amount),
            "total_fee": round(total_fee),
            "pnl_gross": round(total_realized_profit),
            "pnl_net": round(total_realized_profit),
            "symbol_summary": list(symbol_summary.values()),
            "remaining_positions": sorted(remaining_positions, key=lambda x: (x["name"], x["symbol"])),
            "remaining_position_count": len(remaining_positions),
            "remaining_qty_total": remaining_qty_total,
            "remaining_cost_amount": round(remaining_cost_amount),
            "remaining_unrealized_pnl": 0,
            "valuation_available": False,
            "daily_breakdown": [],
            "logs": logs,
            "broker_orders": [],
            "broker_order_count": 0,
            "verified_count": 0,
            "recovered_count": 0,
            "unverified_count": len(logs),
            "excluded_recovery_count": 0,
            "excluded_recovery_logs": [],
            "verification_summary": {
                "kis": 0,
                "local": len(logs),
                "total": len(logs),
            },
        }

    def daily_trade_summary(self, session_date="", sync_broker=True, include_valuation=True):
        """오늘 단타 거래 로그 집계. period_trade_summary를 호출하여 일관성을 유지합니다."""
        today = session_date if session_date else self._now().strftime("%Y%m%d")
        if sync_broker is False and include_valuation is False and self._date_compact(today) == self._now().strftime("%Y%m%d"):
            return self._daily_trade_summary_local_fast(session_date=today)
        return self.period_trade_summary(date_from=today, date_to=today, sync_broker=sync_broker, include_valuation=include_valuation)

    def auto_enabled(self, market="KS"):
        if self._hard_locked():
            return False
        if self._feature_enabled() is False:
            return False
        if self._is_us_market(market):
            modern = str(self._config("daytrade_us_auto_enabled", "")).lower()
            legacy = str(self._config("us_daytrade_auto_enabled", "")).lower()
            if modern in ("true", "false"):
                return modern == "true"
            if legacy in ("true", "false"):
                return legacy == "true"
            return False
        return str(self._config("daytrade_auto_enabled", "false")).lower() == "true"

    def _auto_max_symbols(self, market="KS"):
        market_key = "US" if self._is_us_market(market) else "KS"
        if market_key == "US":
            value = self._safe_int(self._config("daytrade_us_auto_max_symbols", self._config("daytrade_auto_max_symbols", "5")), 5)
            return max(1, min(30, value))
        else:
            value = self._safe_int(self._config("daytrade_ks_auto_max_symbols", self._config("daytrade_auto_max_symbols", "5")), 5)
            return max(1, min(30, value))

    def _apply_ks_market_regime_policy(self, candidates):
        """Route new KR entries to instruments consistent with market breadth."""
        snapshot = {"regime": "NEUTRAL", "reason": "시장 레짐 데이터 없음"}
        if hasattr(self.strategy, "market_regime_snapshot"):
            try:
                snapshot = self.strategy.market_regime_snapshot() or snapshot
            except Exception:
                pass
        regime = str(snapshot.get("regime", "NEUTRAL") or "NEUTRAL").upper()
        inverse_symbols = {"114800", "252670", "251340"}
        bull_leverage_symbols = {"122630", "233740"}
        excluded = []
        allowed = []
        for item in list(candidates or []):
            symbol = str(item.get("symbol", "") or "").strip()
            item_market = str(item.get("market", "KS") or "KS").upper()
            block_reason = ""
            if regime == "RISK_OFF":
                if symbol in bull_leverage_symbols:
                    block_reason = "강한 하락장이라 상승 레버리지 신규 진입을 차단했습니다."
                elif item_market == "KQ" and symbol not in inverse_symbols:
                    block_reason = "강한 하락장이라 코스닥 개별주 신규 진입을 차단했습니다."
            elif regime == "RISK_ON" and symbol in inverse_symbols:
                block_reason = "강한 상승장이라 인버스 신규 진입을 차단했습니다."
            elif regime == "NEUTRAL" and symbol in {"252670", "122630", "233740"}:
                block_reason = "방향성이 불명확해 2배 방향성 ETF 신규 진입을 보류했습니다."
            if block_reason:
                excluded.append({**item, "reason": block_reason})
                continue
            allowed.append(item)

        def priority(item):
            symbol = str(item.get("symbol", "") or "")
            if regime == "RISK_OFF" and symbol in inverse_symbols:
                return 2
            if regime == "RISK_ON" and symbol in bull_leverage_symbols:
                return 2
            return 1

        allowed.sort(key=priority, reverse=True)
        return allowed, excluded, snapshot

    def _cached_recommendation_narrow_for_auto(self, cached, filtered, target_count):
        cached = cached or {}
        filtered = filtered or {}
        cached_leaderboard = list(cached.get("leaderboard", []) or [])
        filtered_leaderboard = list(filtered.get("leaderboard", []) or [])
        cached_limit = self._safe_int(cached.get("leaderboard_limit", 0), 0)
        filtered_limit = self._safe_int(filtered.get("leaderboard_limit", 0), 0)
        cached_count = len(cached_leaderboard)
        filtered_count = len(filtered_leaderboard)
        should_refresh = cached_count < max(1, self._safe_int(target_count, 0)) and cached_limit < filtered_limit
        return should_refresh, {
            "cached_leaderboard_count": cached_count,
            "cached_leaderboard_limit": cached_limit,
            "filtered_leaderboard_count": filtered_count,
            "filtered_leaderboard_limit": filtered_limit,
            "target_count": self._safe_int(target_count, 0),
        }

    def _expand_recommendation_with_candidate_universe(self, recommendation, market="KS", target_count=0, max_count=0):
        payload = dict(recommendation or {})
        leaderboard = list(payload.get("leaderboard", []) or [])
        target = max(0, self._safe_int(target_count, 0))
        limit = max(target, self._safe_int(max_count, 0)) if self._safe_int(max_count, 0) > 0 else target
        if limit <= 0 or len(leaderboard) >= target:
            payload["fast_universe_added_count"] = 0
            payload["fast_universe_expanded"] = False
            payload["candidate_universe_count"] = len(leaderboard)
            return payload

        universe = []
        if self._is_us_market(market):
            if hasattr(self.strategy, "us_candidate_universe"):
                universe = list(self.strategy.us_candidate_universe() or [])
        elif hasattr(self.strategy, "candidate_universe"):
            if hasattr(self.strategy, "refresh_dynamic_candidate_universe"):
                try:
                    self.strategy.refresh_dynamic_candidate_universe(force=False)
                except Exception as e:
                    self._append_runtime_log(
                        "warning",
                        f"국장 유동성 후보 갱신 실패: {str(e)}",
                        dedup_sec=300,
                    )
            universe = list(self.strategy.candidate_universe(market=market) or [])

        existing = {
            (str(item.get("symbol", "") or "").strip(), str(item.get("market", market) or market).upper(), str(item.get("strategy_id", "vrev") or "vrev").strip().lower())
            for item in leaderboard
        }
        added_count = 0
        for item in universe:
            symbol = str(item.get("symbol", "") or "").strip()
            item_market = str(item.get("market", market) or market).upper()
            strategy_id = str(item.get("strategy_id", "vrev") or "vrev").strip().lower()
            key = (symbol, item_market, strategy_id)
            if symbol == "" or key in existing:
                continue
            leaderboard.append({
                "symbol": symbol,
                "market": item_market,
                "name": item.get("name", self.strategy.symbol_name(symbol)),
                "strategy_id": strategy_id,
                "strategy_name": item.get("strategy_name", strategy_id),
                "trade_ready": False,
                "score": self._safe_float(item.get("score", 0), 0),
                "rank_score": self._safe_float(item.get("rank_score", item.get("score", 0)), 0),
                "source": "candidate_universe",
            })
            existing.add(key)
            added_count += 1
            if len(leaderboard) >= limit:
                break

        payload["leaderboard"] = leaderboard[:limit] if limit > 0 else leaderboard
        payload["fast_universe_added_count"] = added_count
        payload["fast_universe_expanded"] = added_count > 0
        payload["candidate_universe_count"] = len(universe)
        return payload

    # Display labels of the new-entry gate stages (auto_candidates).
    _ENTRY_GATE_LABELS = {
        "lock": "종목 잠금",
        "policy_unavailable": "주문 정책 확인 불가",
        "strategy": "실거래 전략 제한",
        "regime": "시장 레짐 제외",
        "quality": "추천 품질 가드",
        "no_candidates": "학습 후보 없음",
    }
    _ENTRY_GATE_HISTORY_STATE = sys.__dict__.setdefault("_stock8_entry_gate_history", {})

    def _order_policy_state(self):
        """Whether the order policy could be read: "ok", "missing" (no policy
        object) or "error" (read failed). Only used to word a block: when
        nothing passed analysis_allowed() because the policy is unreadable,
        the block must not suggest unlocking symbols."""
        policy = getattr(self.struct, "order_policy", None)
        if policy is None:
            return "ok" if _PAPER_MODE else "missing"
        try:
            state = policy.read()
        except Exception:
            return "error"
        if not isinstance(state, dict) or not isinstance(state.get("symbols"), dict):
            return "error"
        return "ok"

    def _log_entry_gate_display_error(self, exc, market="KS"):
        try:
            market_key = self._market_key(market)
            self._append_runtime_log("warning", f"진입 차단 사유 표시 실패 ({market_key}): {type(exc).__name__}: {str(exc)[:120]}",
                                     market=market_key, dedup_sec=3600)
        except Exception:
            pass

    def _annotate_entry_gate(self, guard, market="KS", counts=None, top=None, regime_exclusions=None,
                             market_regime=None, recommendation=None, policy_state="ok"):
        """Label why new entries are blocked. Display and history only: the
        returned dict keeps block_new_entries, issues and trade_ready_count
        exactly as the quality guard produced them."""
        guard = dict(guard or {})
        counts = dict(counts or {})
        blocked = bool(guard.get("block_new_entries"))
        category, reason = "", ""
        if blocked:
            total = self._safe_int(counts.get("leaderboard", 0), 0)
            locked = self._safe_int(counts.get("locked", 0), 0)
            after_lock = total - locked
            after_strategy = after_lock - self._safe_int(counts.get("strategy_blocked", 0), 0)
            eligible = self._safe_int(counts.get("eligible", 0), 0)
            locked_note = f" · 잠김 {locked}개 제외" if locked > 0 else ""
            if total <= 0:
                category = "no_candidates"
                detail = ""
                if isinstance(recommendation, dict):
                    rec_guard = recommendation.get("quality_guard") if isinstance(recommendation.get("quality_guard"), dict) else {}
                    detail = str(recommendation.get("fallback_reason", "") or "") or next(
                        (str(issue) for issue in (rec_guard.get("issues", []) or []) if str(issue).strip()), "")
                else:
                    detail = "추천 결과 없음"
                reason = "학습 후보 없음" + (f" ({detail[:120]})" if detail else "")
            elif after_lock <= 0 and policy_state != "ok":
                category = "policy_unavailable"
                reason = f"주문 정책을 읽지 못해 후보 없음 (추천 {total}개 모두 제외 · 주문 정책·계좌 설정 확인 필요)"
            elif after_lock <= 0:
                category = "lock"
                reason = f"종목 잠금으로 후보 없음 (추천 {total}개 모두 잠김 · 잠금 해제는 사용자 직접)"
            elif after_strategy <= 0:
                category = "strategy"
                reason = f"실거래 허용 전략 후보 없음 (잠금 해제된 {after_lock}개 모두 실거래 미지원 전략{locked_note})"
            elif eligible <= 0:
                category = "regime"
                regime = str((market_regime or {}).get("regime", "") or "")
                first = next((str((row or {}).get("reason", "") or "") for row in (regime_exclusions or [])), "")
                reason = (f"레짐 제외로 후보 없음 (시장 레짐 {regime} · {len(regime_exclusions or [])}개 제외"
                          f"{': ' + first if first else ''}{locked_note})")
            else:
                category = "quality"
                top = top or {}
                name = str(top.get("name", "") or top.get("symbol", "") or "")
                issues = [str(item) for item in (top.get("quality_issues") or guard.get("issues") or []) if str(item).strip()]
                reason = (f"품질 기준 미달 (1순위 {name} {top.get('strategy_id', '')}: {', '.join(issues[:3]) or '세부 사유 없음'}"
                          f" · 후보 {eligible}개 중 통과 0{locked_note})")
        guard["block_category"] = category
        guard["block_reason"] = reason
        guard["filtered_counts"] = counts
        return guard

    def _record_entry_gate_history(self, guard, market="KS", recommendation=None):
        """Append a gate line to the recommendation history when the gate's
        outcome changes. Never raises; a failed write is only logged."""
        try:
            strategy = self.strategy
            append = getattr(strategy, "append_recommendation_history", None)
            if append is None:
                return
            market_key = self._market_key(market)
            # Training snapshots are written by the strategy, which has no
            # runtime log; report its latest failure here once.
            self._surface_history_error(strategy, market_key)
            guard = guard if isinstance(guard, dict) else {}
            rec = recommendation if isinstance(recommendation, dict) else {}
            filtered_counts = guard.get("filtered_counts")
            record = {
                "kind": "entry_gate",
                "market": market_key,
                "mode": _TRADING_MODE,
                "block_new_entries": bool(guard.get("block_new_entries", False)),
                "block_category": str(guard.get("block_category", "") or ""),
                "block_reason": str(guard.get("block_reason", "") or ""),
                "filtered_counts": dict(filtered_counts) if isinstance(filtered_counts, dict) else {},
                "trade_ready_count": guard.get("trade_ready_count"),
                "paper_exploration": bool(guard.get("paper_exploration", False)),
                "recommendation_generated_at": str(rec.get("generated_at", "") or ""),
                "market_regime": str((rec.get("market_regime") or {}).get("regime", "") or ""),
            }
            signature = json.dumps({k: v for k, v in record.items() if k != "block_reason"}, sort_keys=True, default=str)
            state_key = f"{self._data_root()}|{market_key}"
            if self._ENTRY_GATE_HISTORY_STATE.get(state_key) == signature:
                return
            self._ENTRY_GATE_HISTORY_STATE[state_key] = signature
            if append(record, market=market_key) is False:
                self._surface_history_error(strategy, market_key, fallback="원인 미상")
        except Exception as exc:
            try:
                self._append_runtime_log("warning", f"추천 이력 기록 실패 ({market}): {str(exc)[:160]}", dedup_sec=3600)
            except Exception:
                pass

    def _surface_history_error(self, strategy, market_key, fallback=""):
        getter = getattr(strategy, "recommendation_history_error", None)
        error = (getter() or {}) if getter is not None else {}
        message = str(error.get("message", "") or "") or fallback
        state_key = f"error|{self._data_root()}"
        if not message or self._ENTRY_GATE_HISTORY_STATE.get(state_key) == message:
            return
        self._ENTRY_GATE_HISTORY_STATE[state_key] = message
        self._append_runtime_log("warning", f"추천 이력 기록 실패 ({market_key}): {message[:160]}", market=market_key, dedup_sec=3600)

    def _entry_block_from(self, excluded_by_price):
        """The gate entry auto_candidates adds when it blocks new entries."""
        for item in list(excluded_by_price or []):
            if isinstance(item, dict) and not item.get("symbol") and "block_category" in item:
                return {
                    "category": str(item.get("block_category", "") or ""),
                    "label": str(item.get("name", "") or ""),
                    "reason": str(item.get("block_reason", "") or item.get("reason", "") or ""),
                    "filtered_counts": dict(item.get("filtered_counts")) if isinstance(item.get("filtered_counts"), dict) else {},
                }
        return None

    def _entry_block_wait_summary(self, entry_block, results=None, market="KS"):
        counts = entry_block.get("filtered_counts", {}) or {}
        pills = []
        for key, label in (("locked", "잠김"), ("strategy_blocked", "전략 제한"), ("regime_excluded", "레짐 제외")):
            value = self._safe_int(counts.get(key, 0), 0)
            if value > 0:
                pills.append({"reason": label, "count": value})
        failing = self._safe_int(counts.get("eligible", 0), 0) - self._safe_int(counts.get("trade_ready", 0), 0)
        if failing > 0:
            pills.append({"reason": "품질 미달", "count": failing})
        return {
            "market": self._market_key(market),
            "state_label": entry_block.get("label") or "신규 진입 차단",
            "message": entry_block.get("reason", ""),
            "block_category": entry_block.get("category", ""),
            "filtered_counts": dict(counts),
            "checked_count": self._safe_int(counts.get("leaderboard", 0), 0),
            "hold_count": len(list(results or [])),
            "reason_summary": pills,
        }

    def _auto_cycle_wait_summary(self, results, excluded_by_price, daily_loss, market="KS"):
        reason_counts = {}
        for item in list(excluded_by_price or []):
            reason = str((item or {}).get("reason", "") or "").strip()
            label = reason
            if (item or {}).get("block_category"):
                label = self._ENTRY_GATE_LABELS.get(str(item.get("block_category")), label)
            elif "품질" in reason or "검증" in reason or "trade_ready" in reason:
                label = "품질 게이트 대기"
            elif "시드" in reason or "1주" in reason or "상한" in reason:
                label = "시드 대기"
            elif "슬롯" in reason or "보유 종목 수" in reason:
                label = "슬롯 대기"
            elif reason == "":
                label = "기타 대기"
            reason_counts[label] = reason_counts.get(label, 0) + 1
        summary_rows = [
            {"reason": reason, "count": count}
            for reason, count in sorted(reason_counts.items(), key=lambda item: (-item[1], item[0]))
        ]
        return {
            "market": self._market_key(market),
            "result_count": len(list(results or [])),
            "excluded_count": len(list(excluded_by_price or [])),
            "halt_new_buys": bool((daily_loss or {}).get("halt_new_buys", False)),
            "reason_summary": summary_rows,
        }

    def _daytrade_market_open(self, market="KS"):
        if _PAPER_CONTINUOUS:
            return True
        if self._is_us_market(market):
            return self._us_market_open()
        now = self._now()
        if now.weekday() >= 5 or self._ks_holiday(now):
            return False
        hhmm = now.hour * 100 + now.minute
        return 900 <= hhmm < 1520

    def auto_candidates(self, requested_seed=0, force_recommend=False, market="KS"):
        seed_status = self.shared_budget_status(requested_seed=requested_seed, market=market)
        effective_seed = self._safe_float(seed_status.get("effective_daytrade_seed", 0), 0)
        total_seed_krw = self._safe_float(seed_status.get("total_seed_krw", effective_seed), effective_seed)
        max_symbols = self._safe_int(seed_status.get("max_symbols", self._auto_max_symbols(market=market)), self._auto_max_symbols(market=market))
        slot_target_count = self._safe_int(seed_status.get("slot_target_count", max_symbols), max_symbols)

        portfolio = seed_status.get("portfolio", {}) or {}
        if isinstance(portfolio, dict) is False or isinstance(portfolio.get("active_positions", []), list) is False:
            portfolio = self.portfolio_usage(use_live_price=True, market_filter=("US" if self._is_us_market(market) else "KS"))
        used_seed_krw = self._safe_float(seed_status.get("used_seed_krw", portfolio.get("active_entry_seed_krw", portfolio.get("active_cost_krw", 0))), 0)
        position_count = self._safe_int(seed_status.get("position_count", portfolio.get("position_count", 0)), 0)
        remaining_seed_krw = self._safe_float(seed_status.get("remaining_seed_krw", max(0.0, total_seed_krw - used_seed_krw)), 0)
        available_slot_count = self._safe_int(seed_status.get("available_slot_count", max(0, max_symbols - position_count)), max(0, max_symbols - position_count))
        slot_seed_limit_krw = round(self._safe_float(seed_status.get("slot_seed_limit_krw", 0), 0), 2)
        if slot_seed_limit_krw <= 0 and total_seed_krw > 0 and slot_target_count > 0:
            slot_seed_limit_krw = round(max(0.0, total_seed_krw / slot_target_count), 2)
        per_symbol_seed_krw = self._safe_float(seed_status.get("per_symbol_seed_krw", slot_seed_limit_krw), 0)
        # 예산 현황 진단 로그 — 구매 상한이 낮을 때 원인 파악용
        _avail = round(self._safe_float(seed_status.get("available_for_daytrade", 0), 0), 0)
        _withdrawable = round(self._safe_float(seed_status.get("withdrawable_krw", 0), 0), 0)
        _d1 = round(self._safe_float(seed_status.get("d1_deposit_krw", 0), 0), 0)
        _d2 = round(self._safe_float(seed_status.get("d2_deposit_krw", 0), 0), 0)
        _reserve = round(self._safe_float(seed_status.get("infinite_buy_daily_reserve_krw", 0), 0), 0)
        _source = seed_status.get("source", "")
        budget_meta = {
            "market": market,
            "requested_seed": round(self._safe_float(requested_seed, 0), 2),
            "effective_seed": round(effective_seed, 2),
            "total_seed_krw": round(total_seed_krw, 2),
            "used_seed_krw": round(used_seed_krw, 2),
            "remaining_seed_krw": round(remaining_seed_krw, 2),
            "per_symbol_seed_krw": round(per_symbol_seed_krw, 2),
            "slot_seed_limit_krw": round(slot_seed_limit_krw, 2),
            "position_count": position_count,
            "available_slot_count": available_slot_count,
            "slot_target_count": slot_target_count,
            # KIS 잔고 breakdown — 구매 상한 낮은 원인 추적용
            "kis_withdrawable_krw": _withdrawable,
            "kis_d1_deposit_krw": _d1,
            "kis_d2_deposit_krw": _d2,
            "kis_available_for_daytrade": _avail,
            "infinite_buy_reserve_krw": _reserve,
            "balance_source": _source,
        }
        self._append_runtime_log("info", f"단타 후보 계산 시작 ({market})", meta=budget_meta)
        # 구매 상한이 낮을 때 (10만원 미만) 별도 경고 로그
        max_affordable_preview = remaining_seed_krw * self._buy_buffer_ratio() if remaining_seed_krw > 0 else 0.0
        if 0 < max_affordable_preview < 100000:
            self._append_runtime_log(
                "warning",
                f"구매 상한 낮음: 1주당 {max_affordable_preview:,.0f}원 이하만 매수 가능"
                f" (KIS 주문가능금액 {_withdrawable:,.0f}원 / D1 {_d1:,.0f}원 / D2 {_d2:,.0f}원"
                f"{f' / 무한매수 예약금 -{_reserve:,.0f}원' if _reserve > 0 else ''})",
                meta={"withdrawable": _withdrawable, "d1": _d1, "d2": _d2, "reserve": _reserve, "max_affordable": round(max_affordable_preview, 0)},
                dedup_sec=600,
            )

        rows = []
        seen = set()
        active_positions = portfolio.get("active_positions", [])
        active_symbols = {position.get("symbol", "") for position in active_positions if position.get("symbol", "")}
        for position in active_positions:
            symbol = position.get("symbol", "")
            pos_market = position.get("market", "KS")
            if not symbol or symbol in seen or self._is_us_market(pos_market) != self._is_us_market(market):
                continue
            seen.add(symbol)
            rows.append({
                "symbol": symbol,
                "market": pos_market,
                "name": position.get("name", ""),
                "strategy_id": position.get("strategy_id", "vrev"),
                "source": "active_position",
                "score": 999999,
                "position_value_krw": position.get("position_value", 0),
                "decision_reason": "이미 보유 중인 종목이라 신규 진입보다 보유/청산 판단을 우선합니다.",
                "entry_seed_krw": 0.0,
            })
        
        recommendation = None
        affordable_seed_cap_krw = min(remaining_seed_krw, slot_seed_limit_krw) if slot_seed_limit_krw > 0 else remaining_seed_krw
        max_affordable_per_share = affordable_seed_cap_krw * self._buy_buffer_ratio() if affordable_seed_cap_krw > 0 else 0.0
        price_cap_krw = max(0.0, max_affordable_per_share)
        min_day_range_pct = self._safe_float(self._config("daytrade_min_day_range_pct", "3.0"), 3.0)
        target_slot_count = max(1, min(max_symbols, max(position_count + available_slot_count, slot_target_count)))
        slot_seed_limit_krw = round(min(slot_seed_limit_krw if slot_seed_limit_krw > 0 else max(0.0, total_seed_krw / target_slot_count), remaining_seed_krw if remaining_seed_krw > 0 else max(0.0, total_seed_krw / target_slot_count)), 2) if total_seed_krw > 0 else round(max(0.0, slot_seed_limit_krw), 2)
        is_auto_mode = self.auto_enabled(market=market)
        market_open = self._daytrade_market_open(market=market)
        preopen_refresh_window = False
        if self._is_us_market(market):
            preopen_refresh_window = self._us_premarket_open() and market_open is False
        else:
            try:
                seconds_until_open = (self._today_open_kst(market=market) - self._now()).total_seconds()
                preopen_refresh_window = 0 <= seconds_until_open <= 3600
            except Exception:
                preopen_refresh_window = False

        hourly_refresh_sec = max(
            300,
            self._safe_int(
                self._config("daytrade_training_refresh_sec", self._config("daytrade_intraday_retrain_sec", "3600")),
                3600,
            ),
        )
        default_idle_refresh = "43200" if is_auto_mode else self._config("daytrade_recommendation_refresh_sec", "43200")
        idle_refresh_sec = max(hourly_refresh_sec, self._safe_int(default_idle_refresh, 43200))

        if market_open or preopen_refresh_window:
            refresh_sec = hourly_refresh_sec
        else:
            refresh_sec = idle_refresh_sec

        try:
            if self._rule_strategies_paused(market) and not force_recommend:
                # 10-16 23:00: every US rule strategy was paused, yet each cycle
                # retrained them first (minutes of CPU) while the regime ETFs
                # waited for their entry check. Their candidates would be
                # dropped anyway, so reuse the cached leaderboard.
                recommendation = self.strategy.latest_recommendation(allow_stale_day=True, market=market)
            else:
                recommendation = self.strategy.recommend(
                    seed=max(total_seed_krw, requested_seed or 0, 0),
                    force=bool(force_recommend),
                    price_cap=price_cap_krw,
                    max_age_sec=refresh_sec,
                    market=market,
                )
        except Exception as e:
            self._append_runtime_log("warning", f"단타 자동 추천 갱신 실패 ({market}): {str(e)}")
            recommendation = self.strategy.latest_recommendation(
                seed=max(total_seed_krw, requested_seed or 0, 0),
                strategy_id="",
                price_cap=price_cap_krw,
                max_age_sec=max(refresh_sec, 43200),
                allow_stale_day=True,
                market=market,
            ) or self.strategy.latest_recommendation(allow_stale_day=True, market=market)

        # PAPER operation must remain observable even when historical intraday
        # data is temporarily unavailable. The recommendation cache can then
        # legitimately contain an empty leaderboard, which used to leave the
        # automatic cycle with zero symbols forever. Fill only the PAPER
        # leaderboard from the bounded KIS liquidity universe; LIVE keeps the
        # validation gate unchanged.
        # PAPER forward testing looks wider than the open slots (see below).
        paper_exploration_cap = max(1, min(12, self._safe_int(
            self._config("daytrade_paper_exploration_candidates", "8"), 8)))
        if _PAPER_MODE:
            recommendation = self._expand_recommendation_with_candidate_universe(
                recommendation,
                market=market,
                target_count=target_slot_count,
                max_count=max(max_symbols, paper_exploration_cap),
            )
        
        leaderboard = recommendation.get("leaderboard", []) if recommendation else []
        valid = [x for x in leaderboard if x.get("error") is None]
        valid.sort(
            key=lambda x: (
                1 if x.get("trade_ready") else 0,
                self._safe_float(x.get("rank_score", x.get("score", 0)), 0),
                self._safe_float(x.get("validation_return", 0), 0),
                self._safe_float(x.get("validation_win_rate", 0), 0),
                self._safe_float(x.get("validation_robustness", 0), 0),
                self._safe_float(x.get("avg_day_range_pct", 0), 0),
                self._safe_float(x.get("liquidity_score", 0), 0),
            ),
            reverse=True,
        )
        if self._is_us_market(market):
            diversified = []
            used_strategy = set()
            for item in valid:
                strategy_id = str(item.get("strategy_id", "") or "").strip().lower()
                if strategy_id == "" or strategy_id in used_strategy:
                    continue
                diversified.append(item)
                used_strategy.add(strategy_id)
            remaining = [item for item in valid if item not in diversified]
            valid = diversified + remaining

        # Same filters and order as before; the stages are only counted so a
        # block can say which one emptied the list (11-30: every LIVE symbol
        # was locked, yet the log blamed the training quality gate).
        lock_passed = [item for item in valid if self.analysis_allowed(item.get('symbol', ''))]
        live_valid = [item for item in lock_passed if self._live_strategy_allowed(item.get("strategy_id", "vrev"), market=market)]
        strategy_passed_count = len(live_valid)
        regime_exclusions = []
        market_regime = {"regime": "N/A", "reason": "미장 별도 전략"}
        if self._is_us_market(market) is False:
            live_valid, regime_exclusions, market_regime = self._apply_ks_market_regime_policy(live_valid)
        live_quality_guard = self.strategy._build_quality_guard(
            live_valid,
            self.strategy.recommendation_training_defaults(),
            market=market,
        ) if hasattr(self.strategy, "_build_quality_guard") else {
            "block_new_entries": len([row for row in live_valid if row.get("trade_ready")]) <= 0,
            "issues": [],
            "trade_ready_count": len([row for row in live_valid if row.get("trade_ready")]),
        }
        # Labels are display only: if building them fails, keep the guard
        # exactly as the quality check produced it and carry on.
        try:
            policy_state = self._order_policy_state() if valid and not lock_passed else "ok"
            live_quality_guard = self._annotate_entry_gate(
                live_quality_guard,
                market=market,
                counts={
                    "leaderboard": len(valid),
                    "locked": len(valid) - len(lock_passed),
                    "strategy_blocked": len(lock_passed) - strategy_passed_count,
                    "regime_excluded": len(regime_exclusions),
                    "eligible": len(live_valid),
                    "trade_ready": len([row for row in live_valid if row.get("trade_ready")]),
                },
                top=live_valid[0] if live_valid else None,
                regime_exclusions=regime_exclusions,
                market_regime=market_regime,
                recommendation=recommendation,
                policy_state=policy_state,
            )
        except Exception as exc:
            self._log_entry_gate_display_error(exc, market)
        if isinstance(recommendation, dict):
            recommendation["live_quality_guard"] = live_quality_guard
            recommendation["market_regime"] = market_regime
        valid = live_valid

        excluded_by_price = list(regime_exclusions)
        quality_guard = live_quality_guard if isinstance(live_quality_guard, dict) else {}
        paper_exploration = False
        paper_exploration_enabled = str(
            self._config("daytrade_paper_exploration_enabled", "true") or "true"
        ).lower() in ("1", "true", "yes", "y", "on")
        if (
            _PAPER_MODE
            and paper_exploration_enabled
            and quality_guard.get("block_new_entries")
            and len(valid) > 0
        ):
            # The fallback universe exists specifically so PAPER can collect
            # forward evidence when historical minute training is unavailable.
            # Previously those rows were added with trade_ready=False and then
            # immediately rejected by the LIVE quality gate, leaving ON mode
            # permanently unable to evaluate an entry. Keep the normal live
            # signal/evidence/budget/regime guardrails and only bypass the
            # missing-backtest gate for a small, auditable candidate set.
            # Forward testing needs signals to look at. The cap used to follow
            # the slot target (positions + 1), so with one KS seed slot only 1-3
            # candidates were checked per cycle. Seed, slot and per-symbol
            # limits still bound the entries; this only widens the search.
            exploration_limit = paper_exploration_cap
            valid = [
                {**item, "paper_exploration": True}
                for item in valid[:exploration_limit]
            ]
            paper_exploration = True
            quality_guard = {
                **quality_guard,
                "block_new_entries": False,
                "paper_exploration": True,
                "paper_exploration_count": len(valid),
                "training_issues": list(quality_guard.get("issues", []) or []),
                "issues": ["PAPER 전진검증 후보 — 실시간 진입·근거·위험 조건은 그대로 적용"],
            }
            if isinstance(recommendation, dict):
                recommendation["live_quality_guard"] = quality_guard
        elif _PAPER_MODE:
            quality_guard = {**quality_guard, "paper_exploration": False}
        self._record_entry_gate_history(quality_guard, market=market, recommendation=recommendation)
        if quality_guard.get("block_new_entries"):
            guard_reason = str(quality_guard.get("block_reason", "") or "") or " / ".join(quality_guard.get("issues", [])[:3])
            if guard_reason == "":
                guard_reason = "실주문 가능한 V-REV 후보가 없어 신규 진입을 차단했습니다."
            self._append_runtime_log("warning", f"단타 신규 진입 차단 ({self._entry_gate_scope(market)}): {guard_reason}", meta=quality_guard, dedup_sec=300)
            category = str(quality_guard.get("block_category", "") or "")
            filtered_counts = quality_guard.get("filtered_counts")
            excluded_by_price.append({
                "symbol": "",
                "name": self._ENTRY_GATE_LABELS.get(category, "추천 품질 가드"),
                "last_price": 0,
                "max_affordable": round(max_affordable_per_share, 0),
                "reason": (f"추천/훈련 검증 품질이 약해 신규 진입을 차단했습니다. {guard_reason}"
                           if category in ("", "quality") else f"신규 진입 차단: {guard_reason}"),
                "block_category": category,
                "block_reason": guard_reason,
                "filtered_counts": dict(filtered_counts) if isinstance(filtered_counts, dict) else {},
            })
            return {
                "cash_ok": seed_status.get("cash_ok", True) is not False,
                "cash_error": str(seed_status.get("cash_error", "") or ""),
                "effective_seed": round(effective_seed, 2),
                "total_seed_krw": round(total_seed_krw, 2),
                "used_seed_krw": round(used_seed_krw, 2),
                "remaining_seed_krw": round(remaining_seed_krw, 2),
                "per_symbol_seed_krw": round(per_symbol_seed_krw, 2),
                "position_count": position_count,
                "slot_target_count": slot_target_count,
                "available_slot_count": available_slot_count,
                "max_symbols": max_symbols,
                "slot_seed_limit_krw": round(slot_seed_limit_krw, 2),
                "min_day_range_pct": round(min_day_range_pct, 2),
                "max_affordable_per_share": round(max_affordable_per_share, 0),
                "recommendation_refresh_sec": refresh_sec,
                "candidates": rows,
                "excluded_by_price": excluded_by_price,
                "recommendation": recommendation,
                "quality_guard": quality_guard,
            }
        for item in valid:
            symbol = item.get("symbol", "")
            if not symbol or symbol in seen:
                continue

            if bool(item.get("upper_limit_watch_only", False)):
                excluded_by_price.append({
                    "symbol": symbol,
                    "name": item.get("name", ""),
                    "last_price": self._safe_float(item.get("last_price", 0), 0),
                    "max_affordable": round(max_affordable_per_share, 0),
                    "reason": "상한가 근접 종목은 후보 관찰에는 포함하지만 추격 시장가 진입은 보류합니다.",
                })
                continue

            strategy_id = item.get("strategy_id", "vrev")
            item_market = item.get("market", "KS")

            # 미국 시장 전용 전략 필터링
            if self._is_us_market(market):
                if not strategy_id.startswith("us_"):
                    continue
            else: # 한국 시장
                if strategy_id.startswith("us_"):
                    continue
                if strategy_id != "vrev" and not _PAPER_MODE:
                    excluded_by_price.append({
                        "symbol": symbol,
                        "name": item.get("name", ""),
                        "last_price": self._safe_float(item.get("last_price", 0), 0),
                        "max_affordable": round(max_affordable_per_share, 0),
                        "reason": "국내 실시간 분봉 공급이 불안정해 현재 실주문 자동매매는 V-REV 전략만 허용합니다.",
                    })
                    self._append_runtime_log("info", f"단타 후보 제외(실주문 전략 제한): {item.get('name', symbol)} {strategy_id}")
                    continue

            last_price = self._safe_float(item.get("last_price", 0), 0)
            is_new_entry = symbol not in active_symbols
            avg_day_range_pct = self._safe_float(item.get("avg_day_range_pct", 0), 0)
            
            if is_new_entry and available_slot_count <= 0:
                excluded_by_price.append({
                    "symbol": symbol, "name": item.get("name", ""), "last_price": last_price,
                    "max_affordable": round(max_affordable_per_share, 0),
                    "reason": f"보유 종목 수가 최대 {max_symbols}개에 도달해 신규 슬롯이 없습니다.",
                })
                continue

            if is_new_entry and avg_day_range_pct > 0 and avg_day_range_pct < min_day_range_pct:
                excluded_by_price.append({
                    "symbol": symbol, "name": item.get("name", ""), "last_price": last_price,
                    "max_affordable": round(max_affordable_per_share, 0),
                    "reason": f"단타 변동성 부족: 평균 일중 변동폭 {avg_day_range_pct:.2f}% < 최소 {min_day_range_pct:.2f}%",
                })
                self._append_runtime_log(
                    "info",
                    f"단타 후보 제외(변동성 부족): {item.get('name', symbol)} 평균 일중 변동폭 {avg_day_range_pct:.2f}% / 최소 {min_day_range_pct:.2f}%"
                )
                continue
            
            if is_new_entry and self._is_us_market(market) is False and last_price > 0 and max_affordable_per_share > 0 and last_price > max_affordable_per_share:
                excluded_by_price.append({
                    "symbol": symbol, "name": item.get("name", ""), "last_price": last_price,
                    "max_affordable": round(max_affordable_per_share, 0),
                    "reason": f"남은 시드 전액 기준 1주당 {max_affordable_per_share:,.0f}원까지만 진입 가능합니다.",
                })
                self._append_runtime_log("info", f"단타 후보 제외(시드 초과): {item.get('name', symbol)} 주당 {last_price:,.0f}원 / 1주 진입 상한 {max_affordable_per_share:,.0f}원")
                continue

            seen.add(symbol)
            rows.append({
                "symbol": symbol,
                "market": item_market,
                "name": item.get("name", ""),
                "strategy_id": strategy_id,
                "strategy_name": item.get("strategy_name", strategy_id),
                "score": self._safe_float(item.get("score", 0), 0),
                "avg_day_range_pct": self._safe_float(item.get("avg_day_range_pct", 0), 0),
                "avg_intraday_move_pct": self._safe_float(item.get("avg_intraday_move_pct", 0), 0),
                "liquidity_score": self._safe_float(item.get("liquidity_score", 0), 0),
                "last_price": last_price,
                "source": "paper_exploration" if item.get("paper_exploration") else "leaderboard",
                "paper_exploration": bool(item.get("paper_exploration", False)),
                "entry_seed_krw": (
                    self._risk_sized_entry_seed_krw(symbol, strategy_id, item_market, total_seed_krw, remaining_seed_krw)
                    if is_new_entry else 0.0
                ),
                "decision_reason": (
                    f"PAPER 전진검증: 신호가 확인되면 손절폭 기준 위험 균등 금액(최대 슬롯 ₩{slot_seed_limit_krw:,.0f})으로 진입합니다."
                    if item.get("paper_exploration")
                    else f"신호가 확인되면 손절폭 기준 위험 균등 금액(최대 슬롯 ₩{slot_seed_limit_krw:,.0f})으로 진입합니다."
                ),
            })
            if len(rows) >= max(paper_exploration_cap if paper_exploration else max_symbols, len(active_positions)):
                break
        
        return {
            "cash_ok": seed_status.get("cash_ok", True) is not False,
            "cash_error": str(seed_status.get("cash_error", "") or ""),
            "effective_seed": round(effective_seed, 2),
            "total_seed_krw": round(total_seed_krw, 2),
            "used_seed_krw": round(used_seed_krw, 2),
            "remaining_seed_krw": round(remaining_seed_krw, 2),
            "per_symbol_seed_krw": round(per_symbol_seed_krw, 2),
            "position_count": position_count,
            "slot_target_count": slot_target_count,
            "available_slot_count": available_slot_count,
            "max_symbols": max_symbols,
            "slot_seed_limit_krw": round(slot_seed_limit_krw, 2),
            "min_day_range_pct": round(min_day_range_pct, 2),
            "max_affordable_per_share": round(max_affordable_per_share, 0),
            "recommendation_refresh_sec": refresh_sec,
            "candidates": rows,
            "excluded_by_price": excluded_by_price,
            "portfolio": portfolio,
            "recommendation": recommendation,
            "paper_exploration": paper_exploration,
            "quality_guard": quality_guard,
        }

    def auto_cycle(self, requested_seed=0, force_recommend=False, market="KS", user_id=""):
        if self._hard_locked():
            return self._hard_locked_result()
        if self._is_us_market(market):
            return self.us_auto_cycle(requested_seed=requested_seed, force_recommend=force_recommend, user_id=user_id)
        return self.kr_auto_cycle(requested_seed=requested_seed, force_recommend=force_recommend)

    def us_auto_cycle(self, requested_seed=0, force_recommend=False, user_id=""):
        """미국 주식 자동매매 사이클"""
        if self._hard_locked():
            return self._hard_locked_result()
        if self.auto_enabled(market="US") is False:
            return {
                "executed": False,
                "message": "미국주식 단타 자동운용이 비활성 상태입니다.",
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="US"),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="US"),
                "results": [],
                "candidates": [],
            }

        if not self._us_market_open() and not self._us_premarket_open():
            return {
                "executed": False,
                "message": "미국 주식 시장(프리마켓/본장)이 열려있지 않습니다.",
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="US", use_cache_only=True),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, use_cache_only=True, market="US"),
                "results": [],
                "candidates": [],
            }

        candidate_payload = self.auto_candidates(requested_seed=requested_seed, force_recommend=force_recommend, market="US")
        self._append_runtime_log("info", "미국 단타 자동순환 시작", meta={
            "market": "US",
            "user_id": user_id,
            "requested_seed": round(self._safe_float(requested_seed, 0), 2),
            "candidate_count": len(candidate_payload.get("candidates", []) or []),
            "position_count": self._safe_int(candidate_payload.get("position_count", 0), 0),
            "remaining_seed_krw": round(self._safe_float(candidate_payload.get("remaining_seed_krw", 0), 0), 2),
        })

        effective_seed = self._safe_float(candidate_payload.get("effective_seed", 0), 0)
        remaining_seed_krw = self._safe_float(candidate_payload.get("remaining_seed_krw", effective_seed), effective_seed)
        tracked_position_count = self._safe_int(candidate_payload.get("position_count", 0), 0)
        excluded_by_price = candidate_payload.get("excluded_by_price", []) or []
        max_affordable = candidate_payload.get("max_affordable_per_share", 0)

        # US cash comes from the overseas orderable read; a failed KRW read
        # only renames the stop when the seed is 0 anyway.
        cash_block = self._cash_read_block(candidate_payload, "US") if effective_seed <= 0 else ""
        if cash_block:
            return {
                "executed": False,
                "message": cash_block,
                "cash_ok": False,
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="US", use_cache_only=True),
                "results": [],
                "candidates": candidate_payload.get("candidates", []),
                "excluded_by_price": excluded_by_price,
            }

        if effective_seed <= 0:
            return {
                "executed": False,
                "message": "미장 단타에 사용할 수 있는 여유 시드가 없습니다.",
                "budget": self.shared_budget_status(requested_seed=requested_seed, market="US"),
                "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="US"),
                "results": [],
                "candidates": candidate_payload.get("candidates", []),
                "excluded_by_price": excluded_by_price,
            }

        results = []
        executed_count = 0
        candidate_rows = list(candidate_payload.get("candidates", []) or [])
        if str(self._config("daytrade_us_entries_enabled", "true") or "true").strip().lower() != "false":
            # no extra index/scan calls for candidates that would be dropped anyway
            candidate_rows = self._with_regime_trend_candidates(candidate_rows, candidate_payload, market="US")
            candidate_rows = self._with_momentum_candidates(candidate_rows, candidate_payload, market="US")
        candidate_rows = self._without_paused_entries(candidate_rows, market="US")
        slot_seed_limit_krw = self._safe_float(candidate_payload.get("slot_seed_limit_krw", 0), 0)

        for item in candidate_rows:
            symbol = item.get("symbol", "")
            market = item.get("market", "US")
            strategy_id = item.get("strategy_id", "us_premarket")
            remaining_slots = max(0, self._auto_max_symbols(market="US") - tracked_position_count)
            is_new_entry = item.get("source") != "active_position"
            allocation_seed = 0.0
            min_required_seed = self._minimum_entry_seed_krw(self._safe_float(item.get("last_price", 0), 0), market=market)

            if is_new_entry:
                if remaining_seed_krw <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "executed": False,
                        "message": "남은 시드가 없어 신규 진입을 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "WARN",
                        "current_price": self._safe_float(item.get("last_price", 0), 0),
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue
                if remaining_slots <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "executed": False,
                        "message": "보유 종목 수 상한에 도달해 신규 진입을 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "WARN",
                        "current_price": self._safe_float(item.get("last_price", 0), 0),
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue
                allocation_seed = max(
                    self._safe_float(item.get("entry_seed_krw", 0), 0),
                    min_required_seed,
                )
                if slot_seed_limit_krw > 0:
                    allocation_seed = min(allocation_seed, slot_seed_limit_krw)
                allocation_seed = min(remaining_seed_krw, allocation_seed)
            else:
                current_price = max(
                    self._safe_float(item.get("last_price", 0), 0),
                    self._safe_float(item.get("current_price", 0), 0),
                    0,
                )
                current_position_value = self._safe_float(item.get("position_value_krw", 0), 0)
                target_position_seed = slot_seed_limit_krw if slot_seed_limit_krw > 0 else remaining_seed_krw
                addable_seed = max(0.0, target_position_seed - current_position_value)
                # Prices are USD; the allocation and position value are KRW.
                allocation_seed = min(remaining_seed_krw, addable_seed) if addable_seed > 0 else 0.0
                if allocation_seed <= 0:
                    results.append({
                        "symbol": symbol,
                        "market": market,
                        "name": item.get("name", ""),
                        "strategy_id": strategy_id,
                        "executed": False,
                        "message": "종목당 시드 한도에 도달해 추가 매수를 보류했습니다.",
                        "signal": "HOLD",
                        "risk_status": "SAFE",
                        "current_price": current_price,
                        "allocated_seed": 0,
                        "remaining_seed_before": round(remaining_seed_krw, 2),
                        "remaining_seed_after": round(remaining_seed_krw, 2),
                    })
                    continue

            before_seed = remaining_seed_krw
            try:
                outcome = self.execute_live(symbol, market=market, seed=allocation_seed, name=item.get("name", ""), strategy_id=strategy_id,
                                            auto_exit=True)
                action = str(outcome.get("action", "") or outcome.get("status", {}).get("signal", {}).get("action", "HOLD"))
                order_value = self._safe_float(outcome.get("order_value", 0), 0)
                runtime_payload = outcome.get("status", {}).get("runtime", {}) or {}
                if outcome.get("executed"):
                    executed_count += 1
                if (outcome.get("executed") or outcome.get("submitted")) and action.startswith("BUY"):
                    # Reserve the entire KRW allocation until broker reconciliation.
                    # order_value is USD and partial/pending fills still consume cash.
                    if is_new_entry:
                        tracked_position_count += 1
                    remaining_seed_krw = max(0.0, remaining_seed_krw - allocation_seed)
                # A sell acceptance/partial fill is not a freed slot or spendable
                # cash. The next broker-reconciled budget decides both.
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "source": item.get("source", "leaderboard"),
                    "score": item.get("score", 0),
                    "executed": bool(outcome.get("executed", False)),
                    "submitted": bool(outcome.get("submitted", False)),
                    "message": outcome.get("message", ""),
                    "signal": outcome.get("status", {}).get("signal", {}).get("action", "HOLD"),
                    "risk_status": outcome.get("status", {}).get("runtime", {}).get("risk_status", "SAFE"),
                    "current_price": self._safe_float(outcome.get("status", {}).get("signal", {}).get("current_price", 0), 0),
                    "signal_reason": outcome.get("status", {}).get("signal", {}).get("reason", outcome.get("message", "")),
                    "runtime_issues": runtime_payload.get("issues", []),
                    "runtime_warnings": runtime_payload.get("warnings", []),
                    "order_value": round(order_value, 2),
                    "allocated_seed": round(allocation_seed, 2),
                    "remaining_seed_before": round(before_seed, 2),
                    "remaining_seed_after": round(remaining_seed_krw, 2),
                })
            except Exception as e:
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "executed": False,
                    "message": str(e),
                    "signal": "ERROR",
                    "risk_status": "HALT",
                    "current_price": self._safe_float(item.get("last_price", 0), 0),
                    "runtime_issues": [str(e)],
                    "runtime_warnings": [],
                    "order_value": 0,
                    "allocated_seed": round(allocation_seed, 2),
                    "remaining_seed_before": round(before_seed, 2),
                    "remaining_seed_after": round(remaining_seed_krw, 2),
                })

        daily_loss = self.daily_loss_status(requested_seed=effective_seed, market="US")
        try:
            entry_block = self._entry_block_from(excluded_by_price)
        except Exception as exc:
            entry_block = None
            self._append_runtime_log("warning", f"진입 차단 사유 표시 실패 (US): {str(exc)[:120]}", dedup_sec=3600)
        message = f"미국 주식 자동 점검 완료. 후보 {len(candidate_rows)}개를 점검했습니다."
        if executed_count > 0:
            message = f"미국 주식 자동순환으로 {executed_count}건의 주문을 실행했습니다."
        elif len(candidate_rows) == 0 and entry_block:
            message = f"신규 진입 차단: {entry_block['reason']}"
        elif daily_loss.get("halt_new_buys"):
            message = "일일 손실 제한에 도달해 미장 신규 단타 진입을 차단했습니다."

        payload = {
            "executed": executed_count > 0,
            "executed_count": executed_count,
            "message": message,
            "budget": self.shared_budget_status(requested_seed=requested_seed, market="US"),
            "daily_loss": self.daily_loss_status(requested_seed=requested_seed, market="US"),
            "portfolio": self.portfolio_usage(market_filter="US"),
            "results": results,
            "candidates": candidate_payload.get("candidates", []),
            "excluded_by_price": excluded_by_price,
            "max_affordable_per_share": max_affordable,
            "max_symbols": candidate_payload.get("max_symbols", self._auto_max_symbols(market="US")),
        }
        if entry_block:
            # Display only: a failure here must not drop the results above.
            try:
                payload["entry_block"] = entry_block
                if executed_count == 0:
                    payload["wait_summary"] = self._entry_block_wait_summary(entry_block, results, market="US")
            except Exception as exc:
                self._append_runtime_log("warning", f"진입 차단 사유 표시 실패 (US): {str(exc)[:120]}", dedup_sec=3600)
        return payload

    def us_execute_exit_watch(self, requested_seed=0, market="US"):
        """미장 활성 포지션에 대해 자동청산 감시 실행 (신규 매수 없음)"""
        if self._hard_locked():
            return {"executed": False, "executed_count": 0, "watched_count": 0, "message": self._hard_lock_message(), "hard_locked": True, "results": []}
        if self._us_moc_enabled():
            self._us_moc_reconcile_all()
        if not self._us_market_open() and not self._us_premarket_open():
            message = "미장 종료 — 프리마켓 또는 본장 시작 후 자동청산 감시를 재개합니다."
            self._append_runtime_log("info", message, meta={"market": "US", "market_closed": True}, market="US")
            return {
                "executed": False,
                "submitted": False,
                "executed_count": 0,
                "submitted_count": 0,
                "watched_count": 0,
                "market_closed": True,
                "message": message,
                "results": [],
            }
        with self._global_lock("exit_cycle"):
            positions = [p for p in self.active_positions(use_live_price=False, market_filter="US") if self.analysis_allowed(p.get('symbol', ''))]
            results = []
            executed_count = 0
            watched_count = 0
            for item in positions:
                symbol = item.get("symbol", "")
                market = item.get("market", "US")
                strategy_id = item.get("strategy_id", "us_premarket")
                state = self._state_for(symbol, market=market, seed=max(self._safe_float(item.get("current_price", 0), 0) * self._safe_int(item.get("position_qty", 0), 0), 1), name=item.get("name", ""), strategy_id=strategy_id)
                has_watch = (
                    self._safe_int(state.get("position_qty", 0), 0) > 0 and
                    self._safe_float(state.get("avg_price", 0), 0) > 0
                )
                if not has_watch:
                    continue
                watched_count += 1
                if self._us_moc_guard(state, symbol) not in ("off", "idle", "kept"):
                    self._store_state(state)
                exit_replace = ""
                if state.get("pending_sell_order_no"):
                    # An exit resting above the market is cancelled here. The
                    # check itself never sells: only after a broker row shows
                    # it CANCELLED/FILLED (this check's query or the exit's own
                    # sync below) can execute_live send the rest again.
                    try:
                        exit_replace = self._us_exit_replace_check(symbol)
                    except Exception as exc:
                        exit_replace = "error"
                        self._append_runtime_log("warning", f"{symbol} 청산 주문 취소·재주문 점검 실패: {exc}",
                                                 symbol=symbol, market="US", dedup_sec=600)
                outcome = self.execute_live(
                    symbol,
                    market=market,
                    seed=max(self._safe_float(item.get("current_price", 0), 0) * self._safe_int(item.get("position_qty", 0), 0), self._safe_float(requested_seed, 0), 1),
                    name=item.get("name", ""),
                    strategy_id=strategy_id,
                    force=False,
                    allow_buy=False,
                    sync_broker=False,
                    current_price_override=self._safe_float(item.get("current_price", 0), 0),
                    auto_exit=True,
                )
                if outcome.get("executed"):
                    executed_count += 1
                results.append({
                    "symbol": symbol,
                    "market": market,
                    "name": item.get("name", ""),
                    "strategy_id": strategy_id,
                    "executed": bool(outcome.get("executed", False)),
                    "message": outcome.get("message", ""),
                    "signal": outcome.get("status", {}).get("signal", {}).get("action", "HOLD"),
                    "current_price": self._safe_float(item.get("current_price", 0), 0),
                    "watch_active": True,
                    "exit_replace": exit_replace,
                })

            # After the exits, never before them: the orders this loop does not
            # settle (pending buys, sells of zeroed positions, carried orders).
            try:
                followup = self._sync_unwatched_us_pending()
            except Exception as exc:
                followup = {"error": str(exc)[:200]}
            message = "미장 자동청산 감시 대상이 없습니다."
            if watched_count > 0:
                message = f"미장 자동청산 감시 {watched_count}건 점검 완료"
            if executed_count > 0:
                message = f"미장 자동청산 감시로 {executed_count}건 주문을 실행했습니다."
            self._append_runtime_log("info", message, meta={"watched_count": watched_count, "executed_count": executed_count})
            return {"executed": executed_count > 0, "executed_count": executed_count, "watched_count": watched_count,
                    "message": message, "results": results, "pending_followup": followup}

    def _latest_snapshot(self, symbol, market="KS"):
        """
        최신 분봉 스냅샷 반환 (sys 모듈 기반 프로세스 레벨 캐시, TTL 12초)
        exec() 재실행/클래스 재생성에도 캐시 유지.
        """
        import sys as _sys
        # One key with _expire_index_bars_before_bucket: if they drift apart the
        # bucket refetch silently stops and VWAP exits wait for the 180 s reuse.
        _SNAP_KEY = self._SNAPSHOT_CACHE_KEY
        _SNAP_TTL = 12.0
        cache_key = f"{symbol}.{market}"
        now = self._now()
        snapshot_cache = getattr(_sys, _SNAP_KEY, {})
        cached = snapshot_cache.get(cache_key)
        max_session_reuse_sec = 180.0

        def _apply_kis_quote(base_bar):
            """Returns (bar, refreshed). On a failed quote the bar comes back
            unchanged and refreshed is False; callers decide what that means."""
            bar = dict(base_bar or {})
            try:
                if self._is_us_market(market):
                    exchange = self._us_exchange(symbol)
                    quote = self._broker().get_current_price(symbol, exchange=exchange)
                    source_label = "kis_overseas_quote"
                else:
                    quote = self._broker().get_domestic_current_price(symbol)
                    source_label = "kis_domestic_quote"
            except Exception:
                return bar, False
            price = self._safe_float(quote.get("price", 0), 0)
            if price <= 0:
                return bar, False
            quote_open = self._safe_float(quote.get("open", 0), 0)
            quote_high = self._safe_float(quote.get("high", 0), 0)
            quote_low = self._safe_float(quote.get("low", 0), 0)
            bar["close"] = price
            bar["open"] = quote_open if quote_open > 0 else self._safe_float(bar.get("open", price), price)
            bar["high"] = quote_high if quote_high > 0 else price
            bar["low"] = quote_low if quote_low > 0 else price
            bar["timestamp"] = quote.get("timestamp", bar.get("timestamp", ""))
            bar["price_source"] = quote.get("source", source_label)
            # US sessions load one regular-hours day, so their own prev_close
            # is today's first open; the quote carries the real one.
            quote_prev_close = self._safe_float(quote.get("prev_close", 0), 0)
            if quote_prev_close > 0:
                bar["quote_prev_close"] = quote_prev_close
            return bar, True

        def _fallback_snapshot_from_state(reason=""):
            fallback_state = self._state_for(symbol, market=market, seed=0, name="", strategy_id="vrev")
            fallback_price = 0.0
            fallback_source = "cached_state"
            quote_open = 0.0
            quote_high = 0.0
            quote_low = 0.0
            quote_prev_close = 0.0
            try:
                if self._is_us_market(market):
                    exchange = self._us_exchange(symbol)
                    quote = self._broker().get_current_price(symbol, exchange=exchange)
                    default_source = "kis_overseas_quote"
                else:
                    quote = self._broker().get_domestic_current_price(symbol)
                    default_source = "kis_domestic_quote"
                fallback_price = self._safe_float(quote.get("price", 0), 0)
                if fallback_price > 0:
                    fallback_source = quote.get("source", default_source)
                quote_open = self._safe_float(quote.get("open", 0), 0)
                quote_high = self._safe_float(quote.get("high", 0), 0)
                quote_low = self._safe_float(quote.get("low", 0), 0)
                quote_prev_close = self._safe_float(quote.get("prev_close", 0), 0)
            except Exception:
                pass
            if fallback_price <= 0:
                fallback_price = self._safe_float(fallback_state.get("last_price", 0), 0)
            if fallback_price <= 0:
                fallback_price = self._safe_float(fallback_state.get("avg_price", 0), 0)
            anchor_price = max(
                quote_prev_close,
                quote_open,
                self._safe_float(fallback_state.get("anchor_price", 0), 0),
                self._safe_float(fallback_state.get("avg_price", 0), 0),
                fallback_price,
            )
            if fallback_price <= 0 or anchor_price <= 0:
                raise Exception(reason or "라이브 시그널에 사용할 가격 데이터가 없습니다.")
            now_kst = self._now()
            session_date = self._date_display(fallback_state.get("session_date", ""))
            if str(session_date or "").strip() == "":
                session_date = now_kst.strftime("%Y-%m-%d")
            gap_pct = ((fallback_price - anchor_price) / anchor_price * 100) if anchor_price > 0 else 0
            bar = {
                "timestamp": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
                "date": session_date,
                "time": now_kst.strftime("%H:%M"),
                "open": quote_open if quote_open > 0 else anchor_price,
                "high": quote_high if quote_high > 0 else max(anchor_price, fallback_price),
                "low": quote_low if quote_low > 0 else min(anchor_price, fallback_price),
                "close": fallback_price,
                "volume": 0,
                "vwap": 0.0 if self._is_us_market(market) else anchor_price,
                "open_price": quote_open if quote_open > 0 else anchor_price,
                # The broker's own day open (0 when the quote had none): open
                # and open_price above fall back to the anchor, so readers
                # that need the real open read this.
                "quote_open": quote_open,
                "volume_above_ratio": 0.5,
                "volume_below_ratio": 0.5,
                "gap_from_open_pct": round(gap_pct, 4),
                "intraday_range_pct": round(abs(gap_pct), 4),
                "ma_fast": fallback_price,
                "ma_slow": fallback_price,
                "ma_trend": fallback_price,
                "rsi14": 50.0,
                "macd": 0.0,
                "macd_signal": 0.0,
                "macd_hist": 0.0,
                "volume_avg_5": 0.0,
                "volume_surge_ratio": 1.0,
                "breakout_high_20": fallback_price,
                "breakout_low_20": fallback_price,
                "trend_strength_pct": 0.0,
                "vwap_gap_pct": round(gap_pct, 4),
                "bb_upper": fallback_price,
                "bb_lower": fallback_price,
                "bb_mid": fallback_price,
                "price_source": fallback_source if fallback_source == "kis_domestic_quote" else f"{fallback_source}_fallback",
                "intraday_unavailable": True,
            }
            session = {
                "date": session_date,
                "prev_close": quote_prev_close if quote_prev_close > 0 else anchor_price,
                "bars": [bar],
                "fallback": True,
                "fallback_reason": reason,
            }
            return session, bar

        def _stale_bar(base_bar):
            # The quote refresh failed: this price is up to
            # max_session_reuse_sec old. Say so instead of passing it off as a
            # live KIS quote. New buys refuse this source; exits keep their old
            # behaviour (quote_stale_prev_source carries the label they saw).
            bar = dict(base_bar or {})
            bar["quote_stale_prev_source"] = str(bar.get("price_source", "") or "")
            bar["price_source"] = "kis_quote_stale"
            bar["quote_stale"] = True
            return bar

        if cached:
            age = (now - cached["ts"]).total_seconds()
            fail_ts = cached.get("quote_fail_ts")
            if age < _SNAP_TTL and not fail_ts:
                return cached["session"], dict(cached["bar"])  # 캐시 히트 → KIS API 스킵
            dataset_age = (now - cached.get("dataset_ts", cached["ts"])).total_seconds()
            if dataset_age < max_session_reuse_sec:
                # The quote budget is shared with order and exit lookups: after
                # a failure wait _SNAP_TTL before asking KIS again, and keep
                # the stale label meanwhile (never a plain cache hit).
                if fail_ts and (now - fail_ts).total_seconds() < _SNAP_TTL:
                    return cached["session"], _stale_bar(cached.get("bar", {}))
                try:
                    bar, refreshed = _apply_kis_quote(cached.get("bar", {}))
                except Exception:
                    bar, refreshed = dict(cached.get("bar", {}) or {}), False
                if refreshed:
                    bar.pop("quote_stale", None)
                    bar.pop("quote_stale_prev_source", None)
                    snapshot_cache[cache_key] = {"session": cached["session"], "bar": bar, "ts": now,
                                                 "dataset_ts": cached.get("dataset_ts", cached["ts"])}
                    setattr(_sys, _SNAP_KEY, snapshot_cache)
                    return cached["session"], bar
                # Record only the failure time; the original bar, ts and
                # dataset_ts stay as they were.
                failed_entry = dict(cached)
                failed_entry["quote_fail_ts"] = now
                snapshot_cache[cache_key] = failed_entry
                setattr(_sys, _SNAP_KEY, snapshot_cache)
                try:
                    self._append_runtime_log("warning", f"{symbol} KIS 현재가 갱신 실패 — 묵은 시세(최대 {int(max_session_reuse_sec)}초)라 신규 매수를 차단합니다.", symbol=symbol, dedup_sec=600)
                except Exception:
                    pass
                return cached["session"], _stale_bar(cached.get("bar", {}))
        try:
            strategy = self.strategy
            prepare = getattr(strategy, "prepare_live_dataset", None) or strategy._prepare_dataset
            sessions = prepare(symbol, market=market, period="5d", interval="1m")
            minute_status = getattr(type(strategy), "_KS_LIVE_MINUTE_STATUS", None)
            if isinstance(minute_status, dict) and minute_status.get("symbol") == str(symbol):
                if minute_status.get("state") == "error":
                    self._append_runtime_log("warning", f"KS 실시간 분봉(KIS) 조회 실패 — Yahoo 분봉(약 20분 지연)으로 대체: {minute_status.get('message', '')}", symbol=symbol, dedup_sec=1800)
                elif minute_status.get("state") == "ok":
                    self._append_runtime_log("info", "KS 오늘 분봉을 KIS 실시간 분봉으로 계산합니다 (Yahoo 약 20분 지연 대체).", dedup_sec=21600)
            if len(sessions) == 0:
                raise Exception("라이브 시그널에 사용할 분봉 데이터가 없습니다.")
            session = sessions[-1]
            bars = session.get("bars", [])
            if len(bars) == 0:
                raise Exception("라이브 시그널에 사용할 장중 바가 없습니다.")
            # When these bars were fetched: the newest KIS bar is the minute
            # still forming and the session is reused for up to 180 s, so
            # _regime_closed_bar needs it (12-02). A copy: Yahoo sessions are
            # shared through Daytrade._DATASET_CACHE.
            session = {**session, "fetched_at": now.strftime("%Y-%m-%d %H:%M:%S")}
            # Real-time KIS bars end with the minute still forming: its
            # volume is partial, so volume-surge tests almost never passed.
            # Backtests judge closed bars; the quote below supplies the price.
            closed = bars[:-1] if len(bars) > 1 and str(bars[-1].get("timestamp", ""))[:16] == now.strftime("%Y-%m-%d %H:%M") else bars
            bar = dict(closed[-1])
            # _apply_kis_quote catches quote-call failures itself; only a malformed (non-dict) quote reaches this except. Kept as before.
            try:
                bar, _refreshed = _apply_kis_quote(bar)
            except Exception:
                bar["price_source"] = "yfinance_intraday"
        except Exception as e:
            self._append_runtime_log("warning", f"{symbol} 라이브 분봉 fallback: {str(e)}", symbol=symbol, dedup_sec=600)
            session, bar = _fallback_snapshot_from_state(reason=str(e))
        # sys 모듈에 캐시 저장 (exec() 재실행 후에도 유지)
        if not isinstance(snapshot_cache, dict):
            snapshot_cache = {}
        snapshot_cache[cache_key] = {"session": session, "bar": bar, "ts": now, "dataset_ts": now}
        setattr(_sys, _SNAP_KEY, snapshot_cache)
        return session, bar

    def _recent_error_messages(self, state):
        items = state.get("recent_errors", []) or []
        rows = []
        for item in items[-10:]:
            rows.append(self._normalize_display_log_item(item))
        return rows[-5:]

    def _push_state_error(self, state, message):
        items = list(state.get("recent_errors", []) or [])[-4:]
        items.append({
            "timestamp": self._timestamp(),
            "message": message,
        })
        state["recent_errors"] = items
        state["halt_reason"] = message

    def _guardrails(self, symbol, market, seed, state, signal, session, bar, profile, exit_only=False, view_only=False):
        issues = []
        warnings = []
        action = signal.get("action", "HOLD")
        strategy_id = str(signal.get("strategy_id", "vrev") or "vrev")
        is_buy = str(action).startswith("BUY")
        is_sell = str(action).startswith("SELL")
        operational_exit = bool(exit_only or is_sell)
        # A page view reads cached balances and prices; orders never pass this.
        cached_reads = bool(operational_exit or view_only)
        if str(action) != "HOLD":
            for blocker in (self._account_halt_issue(action, market), self._order_failure_cooldown_issue(state, action)):
                if blocker:
                    issues.append(blocker)
        if is_buy and self._buy_blocked_today(state):
            issues.append(f"KIS가 매매불가 종목으로 거부해 오늘은 매수하지 않습니다 ({self._buy_blocked_today(state)[:80]})")
        connection = self.check_kis_connection()
        if connection.get("connected") is False:
            issues.append("KIS API 연결이 준비되지 않았습니다.")
        price_source = signal.get("price_source", "")
        quote_stale = price_source == "kis_quote_stale"
        if is_buy and quote_stale:
            # PAPER and LIVE alike: a quote refresh failed, so this price is old.
            issues.append("KIS 시세 갱신 실패(묵은 시세)로 신규 주문을 차단합니다.")
        elif is_buy and connection.get("is_real") and price_source not in ("kis_domestic_quote", "kis_overseas_quote"):
            issues.append("실전 모드에서는 KIS 실시간 시세가 아니면 신규 주문을 차단합니다.")
        elif price_source not in ("kis_domestic_quote", "kis_overseas_quote"):
            if is_sell:
                warnings.append("청산 신호는 지연 시세에서 계산되었지만 주문은 시장가로 즉시 전송합니다.")
            elif quote_stale:
                warnings.append("KIS 시세 갱신 실패(묵은 시세) 기반입니다.")
            else:
                warnings.append("지연 시세 기반입니다.")
        if bool(bar.get("intraday_unavailable", False)):
            if is_buy and strategy_id != "vrev":
                issues.append("장중 분봉 데이터를 확보하지 못해 신규 주문을 차단합니다.")
            elif is_buy and strategy_id == "vrev" and price_source == "kis_domestic_quote":
                pass
            else:
                warnings.append("장중 분봉이 없어 KIS 현재가/캐시 기준으로만 청산 판단 중입니다.")
        day_range_pct = self._safe_float(bar.get("intraday_range_pct", 0), 0)
        if day_range_pct >= self._safe_float(profile.get("max_live_day_range_pct", 8.5), 8.5):
            if is_buy:
                issues.append(f"장중 변동폭 {day_range_pct:.2f}%로 급변장입니다.")
            else:
                warnings.append(f"장중 변동폭 {day_range_pct:.2f}% 급변장이라 청산만 우선 허용합니다.")
        gap_open = abs(self._safe_float(bar.get("gap_from_open_pct", 0), 0))
        if gap_open >= self._safe_float(profile.get("max_live_gap_pct", 5.5), 5.5):
            if is_buy:
                issues.append(f"시가 대비 괴리율 {gap_open:.2f}%로 과열/급락 상태입니다.")
            else:
                warnings.append(f"시가 대비 괴리율 {gap_open:.2f}% 급변 상태지만 청산은 허용합니다.")
        orders = state.get("orders", []) or []
        cooldown = self._safe_int(profile.get("max_order_cooldown_sec", 20), 20)
        if len(orders) > 0:
            latest = orders[-1]
            try:
                last_ts = datetime.datetime.strptime(latest.get("timestamp", ""), "%Y-%m-%d %H:%M:%S")
                diff = (self._now() - last_ts).total_seconds()
                if diff < cooldown:
                    if is_buy:
                        issues.append(f"최근 주문 후 {cooldown}초 쿨다운이 지나지 않았습니다.")
                    elif is_sell:
                        warnings.append(f"최근 주문 후 {cooldown}초 쿨다운 중이지만 청산은 우선 허용합니다.")
            except Exception:
                pass
        order_value = self._safe_int(signal.get("order_qty", 0), 0) * self._safe_float(signal.get("current_price", 0), 0)
        configured_budget = float(seed) * float(profile.get("budget_ratio", 1.0))
        active_budget = max(configured_budget, float(seed) * self._buy_buffer_ratio())
        if is_buy and order_value > active_budget * 1.02:
            issues.append(f"주문 금액이 현재 배정 시드 ₩{round(active_budget):,}를 초과합니다.")
        # Exit monitoring already synchronizes the broker once before walking
        # all positions. Repeating full domestic+overseas balance calls per
        # symbol creates API bursts and can prevent the sell order itself.
        portfolio = self.portfolio_usage(
            use_live_price=not cached_reads,
            sync_broker=not cached_reads,
            budget_only=is_buy,
        )
        committed_seed = self._safe_float(portfolio.get("active_entry_seed_krw", portfolio.get("active_cost_krw", 0)), 0)
        budget_snapshot = self.shared_budget_status(requested_seed=max(float(seed), committed_seed + order_value), use_cache_only=True)
        portfolio_limit = max(
            self._safe_float(budget_snapshot.get("capacity_daytrade_seed_krw", 0), 0),
            self._safe_float(budget_snapshot.get("total_seed_krw", 0), 0),
            float(seed),
        )
        daily_loss = self.daily_loss_status(requested_seed=seed, use_live_price=not cached_reads, use_cache_only=cached_reads, market=market)
        if is_buy and daily_loss.get("halt_new_buys"):
            issues.append(f"일일 손실 제한 도달: {daily_loss.get('total_pnl', 0):,.0f}원 / 제한 {daily_loss.get('daily_loss_limit_krw', 0):,.0f}원")
        elif is_buy and daily_loss.get("soft_limit_reached"):
            warnings.append(f"일일 손실 제한 구간({daily_loss.get('total_pnl', 0):,.0f}원)이지만 신규 진입은 계속 허용합니다.")
        elif daily_loss.get("halt_new_buys"):
            warnings.append("일일 손실 제한 도달 상태라 신규 진입만 차단하고 청산은 허용합니다.")
        risk_status = "HALT" if len(issues) > 0 else ("WARN" if len(warnings) > 0 else "SAFE")
        return {
            "risk_status": risk_status,
            "halted": len(issues) > 0,
            "issues": issues,
            "warnings": warnings,
            "price_source": price_source,
            "order_value": round(order_value, 2),
            "active_budget": round(active_budget, 2),
            "portfolio": portfolio,
            "daily_loss": daily_loss,
            "mode": "live" if connection.get("is_real") else "paper",
            "connection": connection,
            "portfolio_limit": round(portfolio_limit, 2),
        }

    def active_positions(self, sync_broker=True, use_live_price=True, market_filter=None):
        if sync_broker:
            self._sync_broker_positions(market_filter=market_filter)
        state_map = self._load_state_map()
        rows_map = {}
        default_strategy = self.strategy.defaults().get("strategy", "vrev")

        for key in state_map:
            state = state_map.get(key, {}) or {}
            qty = self._safe_int(state.get("position_qty", 0), 0)
            if qty <= 0:
                continue
            symbol = state.get("symbol", "")
            market = state.get("market", "KS")
            if market_filter is not None:
                if str(market_filter).upper() == "US" and not self._is_us_market(market):
                    continue
                if str(market_filter).upper() != "US" and self._is_us_market(market):
                    continue
            avg_price = self._safe_float(state.get("avg_price", 0), 0)
            current_price = self._safe_float(state.get("last_price", avg_price), avg_price)
            if use_live_price:
                try:
                    _session, bar = self._latest_snapshot(symbol, market=market)
                    current_price = self._safe_float(bar.get("close", 0), 0)
                except Exception:
                    current_price = avg_price
            pnl = ((current_price - avg_price) * qty) if avg_price > 0 else 0.0
            pnl_pct = ((current_price - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
            rows_map[self._state_key(symbol, market)] = {
                "symbol": symbol,
                "market": market,
                "name": state.get("name", self.strategy.symbol_name(symbol)),
                "strategy_id": state.get("strategy_id", default_strategy),
                "strategy_name": self.strategy.strategy_spec(state.get("strategy_id", default_strategy)).get("name", state.get("strategy_id", default_strategy)),
                "position_qty": qty,
                "avg_price": round(avg_price, 4),
                "current_price": round(current_price, 4),
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "updated_at": state.get("updated_at", ""),
                "source": "state",
                "auto_managed": not bool(state.get("broker_unmanaged_position", False)),
                "broker_unmanaged_position": bool(state.get("broker_unmanaged_position", False)),
                "broker_unmanaged_qty": self._safe_int(state.get("broker_unmanaged_qty", 0), 0),
            }

        if use_live_price is False:
            rows = list(rows_map.values())
            rows.sort(key=self._active_position_sort_key)
            return rows

        broker_rows = []
        if str(market_filter or "").upper() != "US":
            try:
                domestic_rows = self._broker().get_domestic_balance().get("holdings", []) or []
                for item in domestic_rows:
                    row = dict(item or {})
                    row["market"] = str(row.get("market", "KS") or "KS").upper()
                    broker_rows.append(row)
            except Exception:
                pass

        if str(market_filter or "").upper() in ("", "US"):
            try:
                overseas_rows = self._broker().get_balance().get("holdings", []) or []
                for item in overseas_rows:
                    row = dict(item or {})
                    row["market"] = "US"
                    broker_rows.append(row)
            except Exception:
                pass

        for item in broker_rows:
            symbol = str(item.get("symbol", "") or "").strip()
            qty = self._safe_int(item.get("qty", 0), 0)
            if symbol == "" or qty <= 0:
                continue
            market = str(item.get("market", "KS") or "KS").upper()
            key = self._state_key(symbol, market)
            state = state_map.get(key, {}) or {}
            avg_price = self._safe_float(item.get("avg_price", state.get("avg_price", 0)), 0)
            current_price = self._safe_float(item.get("current_price", 0), 0)
            eval_amount = self._safe_float(item.get("eval_amount", 0), 0)
            purchase_amount = self._safe_float(item.get("purchase_amount", 0), 0)
            profit_loss = self._safe_float(item.get("profit_loss", 0), 0)
            if qty > 0 and eval_amount > 0 and (current_price <= 0 or abs((current_price * qty) - eval_amount) > max(1.0, eval_amount * 0.2)):
                current_price = eval_amount / qty
            if qty > 0 and purchase_amount > 0:
                avg_price = purchase_amount / qty
            elif qty > 0 and eval_amount > 0 and abs(profit_loss) > 1e-9:
                inferred_cost = max(0.0, eval_amount - profit_loss)
                if inferred_cost > 0 and (avg_price <= 0 or abs((avg_price * qty) - inferred_cost) > max(1.0, inferred_cost * 0.2)):
                    avg_price = inferred_cost / qty
            if current_price <= 0:
                current_price = avg_price
            if eval_amount <= 0 and current_price > 0:
                eval_amount = current_price * qty
            cost_amount = purchase_amount if purchase_amount > 0 else (avg_price * qty if avg_price > 0 else 0.0)
            if cost_amount <= 0 and eval_amount > 0 and abs(profit_loss) > 1e-9:
                cost_amount = max(0.0, eval_amount - profit_loss)
            pnl = profit_loss if abs(profit_loss) > 1e-9 else (((current_price - avg_price) * qty) if avg_price > 0 else 0.0)
            pnl_pct = ((current_price - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
            rows_map[key] = {
                "symbol": symbol,
                "market": market,
                "name": item.get("name", state.get("name", "") or self.strategy.symbol_name(symbol)),
                "strategy_id": state.get("strategy_id", default_strategy),
                "strategy_name": self.strategy.strategy_spec(state.get("strategy_id", default_strategy)).get("name", state.get("strategy_id", default_strategy)),
                "first_buy_date": state.get("first_buy_date", ""),
                "opened_at": self._position_opened_at(state),
                "position_qty": qty,
                "avg_price": round(avg_price, 4),
                "current_price": round(current_price, 4),
                "eval_amount": round(eval_amount, 2),
                "cost_amount": round(cost_amount, 2),
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "updated_at": state.get("updated_at", "") or self._timestamp(),
                "source": "broker",
                "auto_managed": not bool(state.get("broker_unmanaged_position", False)),
                "broker_unmanaged_position": bool(state.get("broker_unmanaged_position", False)),
                "broker_unmanaged_qty": self._safe_int(state.get("broker_unmanaged_qty", 0), 0),
            }

        rows = list(rows_map.values())
        rows.sort(key=self._active_position_sort_key)
        return rows

    def active_positions_from_state(self, market_filter=None):
        """KIS API 호출 없이 state DB만 읽어 포지션 반환 (고속 부트스트랩용).
        market_filter: "US" 등 특정 마켓만 반환 (None이면 전체)
        """
        state_map = self._load_state_map()
        default_strategy = self.strategy.defaults().get("strategy", "vrev")
        rows = []
        for key in state_map:
            state = state_map.get(key, {}) or {}
            qty = self._safe_int(state.get("position_qty", 0), 0)
            if qty <= 0:
                continue
            symbol = state.get("symbol", "")
            market = state.get("market", "KS")
            if market_filter is not None and str(market).upper() != str(market_filter).upper():
                continue
            avg_price = self._safe_float(state.get("avg_price", 0), 0)
            current_price = self._safe_float(state.get("last_price", 0), 0)
            if current_price <= 0:
                current_price = avg_price
            pnl = ((current_price - avg_price) * qty) if avg_price > 0 else 0.0
            pnl_pct = ((current_price - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
            rows.append({
                "symbol": symbol,
                "market": market,
                "name": state.get("name", self.strategy.symbol_name(symbol)),
                "strategy_id": state.get("strategy_id", default_strategy),
                "strategy_name": self.strategy.strategy_spec(state.get("strategy_id", default_strategy)).get("name", state.get("strategy_id", default_strategy)),
                "first_buy_date": state.get("first_buy_date", ""),
                "opened_at": self._position_opened_at(state),
                "position_qty": qty,
                "avg_price": round(avg_price, 4),
                "current_price": round(current_price, 4),
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "updated_at": state.get("updated_at", ""),
                "source": "state_only",
            })
        rows.sort(key=self._active_position_sort_key)
        return rows

    def update_trade_settings(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev", manual_sell_enabled=None, manual_sell_target_price=None, stop_loss_enabled=None, stop_loss_price=None):
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        if manual_sell_enabled is not None:
            state["manual_sell_enabled"] = bool(manual_sell_enabled)
        if manual_sell_target_price is not None:
            value = self._normalize_trigger_price(manual_sell_target_price, market=market)
            state["manual_sell_target_price"] = value if value > 0 else 0.0
        if stop_loss_enabled is not None:
            state["stop_loss_enabled"] = bool(stop_loss_enabled)
        if stop_loss_price is not None:
            value = self._normalize_trigger_price(stop_loss_price, market=market)
            state["stop_loss_price"] = value if value > 0 else 0.0
        self._mark_exit_watch(state, reason="자동청산 감시 설정을 갱신했습니다.")
        state["updated_at"] = self._timestamp()
        self._store_state(state)
        return self.signal_status(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)

    def _breakout_preflight_check(self, symbol, market, bar, profile):
        """volume_breakout 전략 진입 직전 위험 점검 (preflight guard)"""
        issues = []
        current_price = self._safe_float(bar.get("close", 0), 0)
        vwap = self._safe_float(bar.get("vwap", 0), 0)
        breakout_high = self._safe_float(bar.get("breakout_high_20", 0), 0)

        # 1. 돌파폭 검사
        min_breakout_range_pct = self._safe_float(profile.get("min_breakout_range_pct", 0.3), 0.3)
        if breakout_high > 0 and current_price > 0:
            breakout_range_pct = (current_price / breakout_high - 1) * 100
            if breakout_range_pct < min_breakout_range_pct:
                issues.append(f"돌파폭 협소 ({breakout_range_pct:.2f}% < 최소 {min_breakout_range_pct}%)")

        # 2. VWAP 괴리율 검사
        max_vwap_gap_pct = self._safe_float(profile.get("max_vwap_gap_pct_preflight", 1.5), 1.5)
        if vwap > 0 and current_price > 0:
            vwap_gap_pct = (current_price / vwap - 1) * 100
            if vwap_gap_pct > max_vwap_gap_pct:
                issues.append(f"VWAP 과괴리 ({vwap_gap_pct:.2f}% > 최대 {max_vwap_gap_pct}%)")

        # 3. 호가 스프레드 및 슬리피지 위험 점검 (KIS API 필요)
        try:
            hoga = self._broker().search_realtime_hoga(symbol, market)
            if hoga:
                ask1 = self._safe_float(hoga.get("askp1", 0), 0)
                bid1 = self._safe_float(hoga.get("bidp1", 0), 0)
                if ask1 > 0 and bid1 > 0:
                    spread_pct = (ask1 / bid1 - 1) * 100
                    max_spread_pct = self._safe_float(profile.get("max_hoga_spread_pct", 0.3), 0.3)
                    if spread_pct > max_spread_pct:
                        issues.append(f"호가 스프레드 과다 ({spread_pct:.2f}% > 최대 {max_spread_pct}%)")
        except Exception as e:
            self._append_runtime_log("warning", f"{symbol} 호가 조회 실패 (preflight): {e}", symbol=symbol, dedup_sec=300)

        return issues

    def _signal_from_state(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev", sync_broker=True, allow_buy=True, current_price_override=0):
        if str(strategy_id).startswith('paper_selective_'):
            return self._selective_paper_signal(symbol, market, seed, name, strategy_id, sync_broker, allow_buy)
        if str(strategy_id) == 'paper_regime_trend':
            return self._regime_trend_signal(symbol, market, seed, name, strategy_id, sync_broker, allow_buy)
        if str(strategy_id) == 'paper_momentum_ride':
            return self._momentum_signal(symbol, market, seed, name, strategy_id, sync_broker, allow_buy)
        strategy_id = self.strategy._normalize_strategy(strategy_id)
        profile = self._profile_for(symbol, strategy_id=strategy_id, market=market)
        if sync_broker:
            self._sync_broker_positions()
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        us_marks = None
        if self._is_us_market(market):
            # A US sync stores its own result (_sync_us_pending_order) and the
            # pass ends in _store_signal_state, which never stores over order
            # work another pass did meanwhile (12-05 review).
            if state.get("pending_buy_order_no"):
                self._sync_pending_buy(state, symbol, market)
            us_marks = self._us_order_marks(state)
        elif state.get("pending_buy_order_no"):
            self._sync_pending_buy(state, symbol, market)
            self._store_state(state)
        override_price = max(0.0, self._safe_float(current_price_override, 0))
        if allow_buy is False and override_price > 0:
            anchor_price = max(
                self._safe_float(state.get("anchor_price", 0), 0),
                self._safe_float(state.get("avg_price", 0), 0),
                override_price,
            )
            session_date = self._date_display(state.get("session_date", "")) or self._now().strftime("%Y-%m-%d")
            session = {"date": session_date, "prev_close": anchor_price, "bars": []}
            bar = {
                "timestamp": self._timestamp(),
                "date": session_date,
                "open": anchor_price,
                "high": max(anchor_price, override_price),
                "low": min(anchor_price, override_price),
                "close": override_price,
                # No intraday data here: a made-up US VWAP (>= the entry) made
                # us_vwap "VWAP-stop" any position below its entry.
                "vwap": 0.0 if self._is_us_market(market) else anchor_price,
                "volume": 0,
                "rsi14": 50.0,
                "bb_upper": 0.0,
                "bb_lower": 0.0,
                "price_source": "kis_broker_balance",
                "intraday_unavailable": True,
            }
        else:
            session, bar = self._latest_snapshot(symbol, market=market)

        # 실시간 집계 캔들 우선 사용
        agg_candle = self._aggregate_ticks_to_candle(symbol, market)
        if agg_candle and agg_candle.get("close", 0) > 0:
            bar.update(agg_candle)
            bar["price_source"] = "agg_candle"

        session_date = session.get("date", "")

        if state.get("session_date") != session_date:
            position_qty = self._safe_int(state.get("position_qty", 0), 0)
            avg_price = self._safe_float(state.get("avg_price", 0), 0)
            realized_profit = self._safe_float(state.get("realized_profit", 0), 0)
            first_buy_date = state.get("first_buy_date", "")
            buy1_used = bool(state.get("buy1_used", False))
            buy2_used = bool(state.get("buy2_used", False))
            orders = list(state.get("orders", []) or [])
            halt_reason = state.get("halt_reason", "")
            last_signal = state.get("last_signal", "HOLD")
            updated_at = state.get("updated_at", "")
            last_exit_watch_at = state.get("last_exit_watch_at", "")
            last_exit_action = state.get("last_exit_action", "")
            last_exit_reason = state.get("last_exit_reason", "")
            last_exit_order_no = state.get("last_exit_order_no", "")
            last_manual_exit_at = state.get("last_manual_exit_at", "")
            last_exit_price = self._safe_float(state.get("last_exit_price", 0), 0)
            manual_sell_enabled = bool(state.get("manual_sell_enabled", False))
            manual_sell_target_price = self._safe_float(state.get("manual_sell_target_price", 0), 0)
            stop_loss_enabled = bool(state.get("stop_loss_enabled", False))
            stop_loss_price = self._safe_float(state.get("stop_loss_price", 0), 0)
            recent_errors = list(state.get("recent_errors", []) or [])
            carried_overnight = position_qty > 0
            carried_orders = self._session_carry_pending(state, market)
            # The user's own shares are still there after the date change; the
            # mark is what refuses a buy of the symbol (12-05 review C3). Only
            # the balance sync clears it (continuous absence).
            unmanaged_mark = {key: state[key] for key in ("broker_unmanaged_position", "broker_unmanaged_qty")
                              if key in state}
            state.update(self._default_state(symbol, market, seed, name=name or state.get("name", ""), strategy_id=strategy_id))
            state.update(carried_orders)
            state.update(unmanaged_mark)
            state["position_qty"] = position_qty
            state["avg_price"] = avg_price
            state["realized_profit"] = realized_profit
            state["first_buy_date"] = first_buy_date
            state["buy1_used"] = buy1_used
            state["buy2_used"] = buy2_used
            state["orders"] = orders
            state["halt_reason"] = halt_reason
            state["last_signal"] = last_signal
            state["updated_at"] = updated_at
            state["last_exit_watch_at"] = last_exit_watch_at
            state["last_exit_action"] = last_exit_action
            state["last_exit_reason"] = last_exit_reason
            state["last_exit_order_no"] = last_exit_order_no
            state["last_manual_exit_at"] = last_manual_exit_at
            state["last_exit_price"] = last_exit_price
            state["manual_sell_enabled"] = manual_sell_enabled
            state["manual_sell_target_price"] = manual_sell_target_price
            state["stop_loss_enabled"] = stop_loss_enabled
            state["stop_loss_price"] = stop_loss_price
            state["recent_errors"] = recent_errors
            state["carried_overnight"] = carried_overnight
            if carried_overnight:
                state["buy1_used"] = True
                state["buy2_used"] = True
            state["session_date"] = session_date

        current_price = self._safe_float(bar.get("close", 0))
        prev_close = self._safe_float(session.get("prev_close", 0), 0)
        if self._is_us_market(market) and self._safe_float(bar.get("quote_prev_close", 0), 0) > 0:
            prev_close = self._safe_float(bar.get("quote_prev_close", 0), 0)
        session_open = self._safe_float(bar.get("open", 0), 0)
        vwap_price = self._safe_float(bar.get("vwap", 0), 0)
        anchor_candidates = [price for price in [prev_close, session_open, vwap_price] if price > 0]
        anchor = max(anchor_candidates) if len(anchor_candidates) > 0 else current_price
        if not self._is_us_market(market):
            # Match the research anchor; never replace yesterday's close with today's VWAP/open.
            anchor = prev_close
        state_position_qty = self._safe_int(state.get("position_qty", 0), 0)
        state_avg_price = self._safe_float(state.get("avg_price", 0), 0)
        if allow_buy or state_position_qty <= 0:
            budget_context = self._market_buy_budget(seed, current_price, market=market)
        else:
            # Exit-only heartbeat does not need buying-power, FX or balance
            # endpoints. Those calls are slow and can consume the gateway quota
            # needed by the actual sell order.
            local_budget = max(self._safe_float(seed, 0), state_position_qty * max(current_price, state_avg_price, 0))
            budget_context = {
                "requested_seed_krw": self._safe_float(seed, 0),
                "buy_budget": 0.0,
                "budget_total": local_budget,
                "budget_currency": "KRW",
                "price_currency": "KRW",
                "usd_krw": 0.0,
            }
        budget_total = self._safe_float(budget_context.get("budget_total", seed), 0)
        buy_budget = self._safe_float(budget_context.get("buy_budget", seed), 0)
        buy1_trigger_pct = self._safe_float(profile.get("buy_trigger_1_pct", -0.1), -0.1)
        buy2_trigger_pct = self._safe_float(profile.get("buy_trigger_2_pct", -0.8), -0.8)
        if anchor > 0 and current_price >= anchor * 1.01:
            buy1_trigger_pct = max(buy1_trigger_pct, -0.05)
            buy2_trigger_pct = max(buy2_trigger_pct, -0.4)
        buy1_trigger = anchor * (1 + buy1_trigger_pct / 100)
        buy2_trigger = anchor * (1 + buy2_trigger_pct / 100)
        avg_price = self._safe_float(state.get("avg_price", 0), 0)
        position_qty = int(state.get("position_qty", 0) or 0)
        manual_sell_enabled = bool(state.get("manual_sell_enabled", False))
        manual_sell_target_price = self._safe_float(state.get("manual_sell_target_price", 0), 0)
        stop_loss_enabled = bool(state.get("stop_loss_enabled", False))
        stop_loss_price = self._safe_float(state.get("stop_loss_price", 0), 0)
        reentry_cooldown = self._reentry_cooldown_status(state, profile, market=market)
        profit_reentry_guard_buy1 = self._profit_reentry_guard(state, profile, current_price=current_price, trigger_price=buy1_trigger)
        profit_reentry_guard_buy2 = self._profit_reentry_guard(state, profile, current_price=current_price, trigger_price=buy2_trigger)

        signal = {
            "action": "HOLD",
            "reason": "현재 실행할 신호가 없습니다.",
            "order_qty": 0,
            "current_price": round(current_price, 4),
            "anchor_price": round(anchor, 4),
            "anchor_prev_close": round(prev_close, 4),
            "anchor_open": round(session_open, 4),
            "anchor_vwap": round(vwap_price, 4),
            "buy1_trigger_pct": round(buy1_trigger_pct, 4),
            "buy2_trigger_pct": round(buy2_trigger_pct, 4),
            "buy1_trigger": round(buy1_trigger, 4),
            "buy2_trigger": round(buy2_trigger, 4),
            "avg_price": round(avg_price, 4),
            "position_qty": position_qty,
            "manual_sell_enabled": manual_sell_enabled,
            "manual_sell_target_price": round(manual_sell_target_price, 4),
            "stop_loss_enabled": stop_loss_enabled,
            "stop_loss_price": round(stop_loss_price, 4),
            "last_exit_action": reentry_cooldown.get("action", ""),
            "reentry_cooldown_active": bool(reentry_cooldown.get("active", False)),
            "reentry_cooldown_remaining_sec": self._safe_int(reentry_cooldown.get("remaining_sec", 0), 0),
            "profit_reentry_guard_active": bool(profit_reentry_guard_buy1.get("active", False) or profit_reentry_guard_buy2.get("active", False)),
            "profit_reentry_guard_price": round(self._safe_float(profit_reentry_guard_buy1.get("required_price", 0), 0), 4),
            "last_exit_price": round(self._safe_float(state.get("last_exit_price", 0), 0), 4),
            "price_source": bar.get("price_source", "yfinance_intraday"),
            "session_date": session_date,
            "strategy_id": strategy_id,
            "strategy_name": self.strategy.strategy_spec(strategy_id).get("name", strategy_id),
            "requested_seed_krw": round(self._safe_float(budget_context.get("requested_seed_krw", seed), 0), 2),
            "buy_budget": round(self._safe_float(budget_context.get("buy_budget", seed), 0), 4),
            "budget_total": round(self._safe_float(budget_context.get("budget_total", seed), 0), 4),
            "budget_currency": budget_context.get("budget_currency", "KRW"),
            "price_currency": budget_context.get("price_currency", "KRW"),
            "usd_krw": round(self._safe_float(budget_context.get("usd_krw", 0), 0), 4),
        }

        carried_overnight = bool(state.get("carried_overnight", False))
        minutes_since_open = self._minutes_since_market_open(market=market)

        sell_priority_hit = False
        if position_qty > 0 and avg_price > 0:
            _stop_loss_pct_val = self._strategy_stop_pct(strategy_id, profile, market)
            _auto_stop_price = self._auto_stop_level(avg_price, _stop_loss_pct_val, market)
            _jackpot_pct_val = float(profile.get("jackpot_take_profit_pct", 2.0))
            _jackpot = avg_price * (1 + _jackpot_pct_val / 100)
            _jackpot_soft_exit_guard = _jackpot * self._safe_float(profile.get("jackpot_soft_exit_guard_ratio", 0.995), 0.995)
            _recent_target = anchor * (1 + float(profile.get("recent_lot_take_profit_pct", 0.6)) / 100)
            _rescue_target = avg_price * (1 + float(profile.get("rescue_take_profit_pct", 0.5)) / 100)
            _bb_upper_live = self._safe_float(bar.get("bb_upper", 0), 0)
            _rsi_live = self._safe_float(bar.get("rsi14", 50), 50)
            _rsi_exit_overbought = self._safe_float(profile.get("rsi_exit_overbought", 75), 75)
            sell_priority_hit = (
                (stop_loss_enabled and stop_loss_price > 0 and current_price <= stop_loss_price)
                or (manual_sell_enabled and manual_sell_target_price > 0 and current_price >= manual_sell_target_price)
                or (_auto_stop_price > 0 and current_price <= _auto_stop_price)
                or (strategy_id == "vrev" and current_price >= _jackpot)
                or (strategy_id == "vrev" and current_price >= _jackpot_soft_exit_guard)
                or (strategy_id == "vrev" and _bb_upper_live > 0 and current_price >= _bb_upper_live and current_price >= avg_price)
                or (strategy_id == "vrev" and _rsi_live >= _rsi_exit_overbought and current_price >= avg_price)
                or (strategy_id == "vrev" and current_price >= _recent_target)
                or (strategy_id == "vrev" and state.get("buy2_used") and current_price >= _rescue_target)
            )

        ks_close_window = not self._is_us_market(market) and self._is_market_close_approaching(market)
        if allow_buy and ks_close_window and position_qty == 0 and strategy_id in ("vrev", "volume_breakout"):
            # A fill here would be judged by the close rule minutes later
            # (sold for fees or carried unplanned), so no new KS entries.
            signal.update({
                "action": "HOLD",
                "reason": "장마감 정리 구간이라 신규 진입하지 않습니다.",
                "order_qty": 0,
            })
        elif allow_buy and strategy_id == "vrev" and position_qty == 0 and state.get("buy1_used") == False and current_price <= buy1_trigger and reentry_cooldown.get("active") is False and profit_reentry_guard_buy1.get("active") is False:
            vrev_preflight_issues = self._vrev_preflight_check(symbol, market, bar, profile)
            if len(vrev_preflight_issues) > 0:
                signal.update({
                    "action": "HOLD",
                    "reason": f"vrev 진입 보류: {vrev_preflight_issues[0]}",
                    "order_qty": 0,
                    "preflight_issues": vrev_preflight_issues,
                })
            else:
                signal.update({
                    "action": "BUY1",
                    "reason": "1차 눌림 구간 진입 신호",
                    "order_qty": self._buy_qty(buy_budget, current_price),
                })
        elif allow_buy and strategy_id == "vrev" and position_qty > 0 and carried_overnight is False and ks_close_window is False and state.get("buy1_used") == True and state.get("buy2_used") == False and current_price <= buy2_trigger and sell_priority_hit is False and reentry_cooldown.get("active") is False and profit_reentry_guard_buy2.get("active") is False:
            vrev_preflight_issues = self._vrev_preflight_check(symbol, market, bar, profile)
            if len(vrev_preflight_issues) > 0:
                signal.update({
                    "action": "HOLD",
                    "reason": f"vrev 진입 보류: {vrev_preflight_issues[0]}",
                    "order_qty": 0,
                    "preflight_issues": vrev_preflight_issues,
                })
            else:
                signal.update({
                    "action": "BUY2",
                    "reason": "2차 깊은 눌림 구간 진입 신호",
                    "order_qty": self._buy_qty(buy_budget, current_price),
                })
        elif strategy_id == "volume_breakout" and position_qty == 0:
            # volume_breakout 메타데이터 수집
            breakout_meta = {
                "breakout_high_20": self._safe_float(bar.get("breakout_high_20", 0), 0),
                "breakout_low_20": self._safe_float(bar.get("breakout_low_20", 0), 0),
                "volume_surge_ratio": self._safe_float(bar.get("volume_surge_ratio", 0), 0),
                "vwap_gap_pct": self._safe_float(bar.get("vwap_gap_pct", 0), 0),
                "preflight_issues": [],
            }

            signal_bar = self._volume_breakout_signal_bar(session, bar, profile, current_price)
            if signal_bar is not None:
                breakout_meta["signal_bar"] = str(signal_bar.get("timestamp", "") or "")
                preflight_issues = self._breakout_preflight_check(symbol, market, bar, profile)
                breakout_meta["preflight_issues"] = preflight_issues

                if preflight_issues:
                    signal.update({
                        "action": "HOLD",
                        "reason": f"진입 가드 실패: {', '.join(preflight_issues)}",
                        "breakout_meta": breakout_meta,
                    })
                else:
                    shadow_mode = False if _PAPER_MODE else profile.get("shadow_mode", True)
                    if shadow_mode:
                        order_qty = self._buy_qty(buy_budget, current_price)
                        breakout_meta["mock_trade"] = {
                            "price": current_price,
                            "qty": order_qty,
                            "budget": buy_budget
                        }
                        signal.update({
                            "action": "HOLD",
                            "reason": "shadow mode",
                            "breakout_meta": breakout_meta,
                        })
                    else:
                        signal.update({
                            "action": "BUY",
                            "reason": "거래량 돌파 신호",
                            "order_qty": self._buy_qty(buy_budget, current_price),
                            "breakout_meta": breakout_meta,
                        })
            signal["breakout_meta"] = breakout_meta

        # ── US 프리마켓 갭업 하따 전략 ──────────────────────────────────────
        elif strategy_id == "us_premarket" and position_qty == 0:
            premarket_gap_min = self._safe_float(profile.get("premarket_gap_min_pct", 5.0), 5.0)
            entry_drawdown_min = self._safe_float(profile.get("entry_drawdown_min_pct", 3.0), 3.0)
            entry_drawdown_max = self._safe_float(profile.get("entry_drawdown_max_pct", 10.0), 10.0)
            min_volume_usd = self._safe_float(profile.get("min_volume_usd", 2_000_000), 2_000_000)
            # 갭 = 당일 시가 vs 전일 종가 (백테스트 _simulate_us_premarket_session과 동일).
            # It used the current price against today's open, so a gap-up
            # that faded read as a negative "gap".
            day_open = session_open if session_open > 0 else current_price
            gap_pct = (day_open - prev_close) / prev_close * 100 if prev_close > 0 else 0
            intraday_high = self._safe_float(bar.get("high", current_price), current_price)
            drawdown_from_high_pct = (intraday_high - current_price) / intraday_high * 100 if intraday_high > 0 else 0
            # 거래대금 = 당일 누적 close * volume (USD). One 1-minute bar's
            # dollar volume almost never reaches the $2M floor, which quietly
            # blocked nearly every entry.
            estimated_volume_usd = sum(
                self._safe_float(row.get("close", 0), 0) * self._safe_int(row.get("volume", 0), 0)
                for row in list((session or {}).get("bars", []) or [])
            ) or self._safe_float(bar.get("close", 0), 0) * self._safe_int(bar.get("volume", 0), 0)
            us_meta = {
                "gap_pct": round(gap_pct, 4),
                "drawdown_from_high_pct": round(drawdown_from_high_pct, 4),
                "intraday_high": round(intraday_high, 4),
                "estimated_volume_usd": round(estimated_volume_usd, 2),
                "premarket_gap_min": premarket_gap_min,
                "entry_drawdown_min": entry_drawdown_min,
                "entry_drawdown_max": entry_drawdown_max,
            }
            if gap_pct < premarket_gap_min:
                signal.update({
                    "action": "HOLD",
                    "reason": f"프리마켓 갭 {gap_pct:.2f}% < 최소 {premarket_gap_min:.1f}%",
                    "us_meta": us_meta,
                })
            elif drawdown_from_high_pct < entry_drawdown_min:
                signal.update({
                    "action": "HOLD",
                    "reason": f"되밀림 {drawdown_from_high_pct:.2f}% < 최소 {entry_drawdown_min:.1f}%",
                    "us_meta": us_meta,
                })
            elif drawdown_from_high_pct > entry_drawdown_max:
                signal.update({
                    "action": "HOLD",
                    "reason": f"되밀림 과다 {drawdown_from_high_pct:.2f}% > 최대 {entry_drawdown_max:.1f}%",
                    "us_meta": us_meta,
                })
            elif estimated_volume_usd > 0 and estimated_volume_usd < min_volume_usd:
                signal.update({
                    "action": "HOLD",
                    "reason": f"거래대금 ${estimated_volume_usd:,.0f} < 최소 ${min_volume_usd:,.0f}",
                    "us_meta": us_meta,
                })
            else:
                shadow_mode = False if _PAPER_MODE else profile.get("shadow_mode", True)
                if shadow_mode:
                    us_meta["mock_trade"] = {
                        "price": current_price,
                        "qty": self._buy_qty(buy_budget, current_price),
                        "budget": buy_budget,
                    }
                    signal.update({
                        "action": "HOLD",
                        "reason": f"us_premarket shadow mode — 갭 {gap_pct:.1f}% / 되밀림 {drawdown_from_high_pct:.1f}%",
                        "us_meta": us_meta,
                    })
                else:
                    signal.update({
                        "action": "BUY",
                        "reason": f"US 프리마켓 갭업 {gap_pct:.1f}% 후 되밀림 진입 ({drawdown_from_high_pct:.1f}%)",
                        "order_qty": self._buy_qty(buy_budget, current_price),
                        "us_meta": us_meta,
                    })

        # ── US 개장 돌파 전략 ────────────────────────────────────────────────
        # ── US 백테스트 규칙 전략 (breakout / pullback / vwap / opening_reclaim) ──
        # Entries replay today's closed bars through the entry rule the backtest
        # (what training validated) uses. The hand-written live rules read bar
        # fields nothing produced (prev_high, avg_volume): us_breakout could
        # never buy and us_pullback's volume test compared raw volume with 2.
        elif strategy_id in self._US_RULE_STRATEGIES and position_qty == 0:
            replay = self._us_rule_replay(strategy_id, profile, session)
            shadow_mode = False if _PAPER_MODE else profile.get("shadow_mode", True)
            us_meta = {"rule_source": "backtest", "bars": (replay or {}).get("bars", 0),
                       "last_bar": (replay or {}).get("last_time", "")}
            if replay is None:
                signal.update({"action": "HOLD", "reason": "백테스트 진입 규칙을 평가할 분봉이 없습니다.", "us_meta": us_meta})
            elif replay["stale"]:
                signal.update({"action": "HOLD", "reason": f"분봉 지연 ({replay['last_time']}) — 진입 보류", "us_meta": us_meta})
            elif not replay["fired"]:
                signal.update({"action": "HOLD", "reason": f"{strategy_id} 진입 조건 미충족 (백테스트 규칙, {replay['bars']}번째 분봉)", "us_meta": us_meta})
            elif shadow_mode:
                us_meta["mock_trade"] = {"price": current_price, "qty": self._buy_qty(buy_budget, current_price)}
                signal.update({"action": "HOLD", "reason": f"{strategy_id} shadow mode — 백테스트 진입 규칙 충족", "us_meta": us_meta})
            else:
                signal.update({"action": "BUY", "reason": f"{strategy_id} 백테스트 진입 규칙 충족 ({replay['bars']}번째 분봉)",
                               "order_qty": self._buy_qty(buy_budget, current_price), "us_meta": us_meta})

        # 보유 포지션 청산 로직
        elif position_qty > 0 and avg_price > 0:
            jackpot_pct_val = float(profile.get("jackpot_take_profit_pct", 2.0))
            jackpot = avg_price * (1 + jackpot_pct_val / 100)
            jackpot_soft_exit_guard = jackpot * self._safe_float(profile.get("jackpot_soft_exit_guard_ratio", 0.995), 0.995)
            recent_target = anchor * (1 + float(profile.get("recent_lot_take_profit_pct", 0.6)) / 100)
            rescue_target = avg_price * (1 + float(profile.get("rescue_take_profit_pct", 0.5)) / 100)
            stop_loss_pct_val = self._strategy_stop_pct(strategy_id, profile, market)
            auto_stop_price = self._auto_stop_level(avg_price, stop_loss_pct_val, market)
            break_even_price = self._break_even_price(avg_price, symbol, name or state.get("name", ""))
            bb_upper_live = self._safe_float(bar.get("bb_upper", 0), 0)
            stop_touch_price = current_price
            auto_stop_hit = auto_stop_price > 0 and current_price <= auto_stop_price
            rsi_live = self._safe_float(bar.get("rsi14", 50), 50)
            rsi_exit_overbought = self._safe_float(profile.get("rsi_exit_overbought", 75), 75)
            chunk_qty = max(1, min(position_qty, self._chunk_qty(budget_total, current_price)))
            signal.update({
                "jackpot_target": round(jackpot, 4),
                "recent_target": round(recent_target, 4),
                "rescue_target": round(rescue_target, 4),
                "auto_stop_price": auto_stop_price,
                "stop_touch_price": round(stop_touch_price, 4),
                "break_even_price": round(break_even_price, 4),
                "bb_upper_live": round(bb_upper_live, 4),
                "rsi_live": round(rsi_live, 2),
            })
            overnight_policy = self._overnight_carry_policy(state, profile, bar, current_price=current_price, avg_price=avg_price, market=market)
            # ── 사전 예약 매도 동기화 (pending sell order 체결 확인 + 가격 이탈 취소) ──
            _pending_order_before = state.get("pending_sell_order_no")
            _pending_status = self._sync_pending_sell(state, symbol, market, current_price=current_price)
            if us_marks is not None and _pending_order_before:
                us_marks["pending_sell"] = self._normalized_order_no(state.get("pending_sell_order_no"))
            _has_pending = False
            if _pending_status == "filled":
                _filled_price_label = round(state.get("pending_sell_price", 0) or jackpot)
                signal["reason"] = f"사전 예약 지정가 매도 체결 완료 (₩{_filled_price_label:,})"
                _has_pending = True
            elif _pending_status == "open":
                pending_stop_hit = (
                    (stop_loss_enabled and stop_loss_price > 0 and current_price <= stop_loss_price)
                    or auto_stop_hit
                )
                if pending_stop_hit and self._pending_sell_is_reservation(state):
                    self._request_pending_sell_cancel(state, symbol)
                    signal.update({
                        "action": "HOLD",
                        "reason": "손절 전 기존 매도 취소 확인 중 · 중복 매도 방지",
                        "order_qty": 0,
                    })
                    _has_pending = True
                    self._append_runtime_log("warning", f"{symbol} 기존 매도 취소 확인 대기 중입니다. 확인 전 추가 매도를 보류합니다.", symbol=symbol, strategy_id=strategy_id, dedup_sec=60)
                elif self._pending_sell_is_reservation(state):
                    signal.update({
                        "action": "HOLD",
                        "reason": f"지정가 매도 예약 대기 중 ₩{round(state.get('pending_sell_price', 0)):,} — 체결 감시 중",
                        "order_qty": 0,
                    })
                    _has_pending = True
                else:
                    # A market exit is already working; never resend it here.
                    # (A US exit resting above the market is cancelled by the
                    # exit watch: _us_exit_replace_check.)
                    waiting = "주문 체결 확인 대기 중"
                    if self._same_order_no(state.get("pending_sell_cancel_requested_order"), state.get("pending_sell_order_no")):
                        waiting = ("주문 취소 확인됨 · 재확인 후 남은 수량 재주문" if state.get("pending_sell_cancel_seen_at")
                                   else "주문 취소 요청 · 브로커 확인 대기 중 (확인 후 남은 수량 재주문)")
                    if state.get("pending_sell_exit_hold_reason") and \
                            self._same_order_no(state.get("pending_sell_exit_hold_order"), state.get("pending_sell_order_no")):
                        waiting = f"청산 보류: {state.get('pending_sell_exit_hold_reason')}"
                    signal.update({
                        "action": "HOLD",
                        "reason": f"{self._pending_sell_exit_action(state)} {waiting} · 중복 매도 방지",
                        "order_qty": 0,
                    })
                    _has_pending = True
            if not _has_pending:
                overnight_open_grace_minutes = max(0, self._safe_int(profile.get("overnight_open_grace_minutes", 18), 18))
                overnight_panic_stop_loss_pct = abs(self._safe_float(profile.get("overnight_panic_stop_loss_pct", 3.2), 3.2))
                close_liquidity_take_profit_pct = max(0.0, self._safe_float(profile.get("close_liquidity_take_profit_pct", 0.4), 0.4))
                close_liquidity_take_profit_price = avg_price * (1 + close_liquidity_take_profit_pct / 100) if avg_price > 0 else 0
                pnl_pct = ((current_price / avg_price) - 1) * 100 if current_price > 0 and avg_price > 0 else 0.0
                overnight_grace_active = (
                    strategy_id == "vrev"
                    and carried_overnight
                    and minutes_since_open >= 0
                    and minutes_since_open < overnight_open_grace_minutes
                    and pnl_pct > (-1.0 * overnight_panic_stop_loss_pct)
                )
                breakout_exit = self._volume_breakout_exit(current_price, avg_price, profile, bar) if strategy_id == "volume_breakout" else None
                if self._is_market_close_approaching(market) and strategy_id == "vrev":
                    if close_liquidity_take_profit_price > 0 and current_price >= close_liquidity_take_profit_price:
                        signal.update({
                            "action": "SELL_FULL",
                            "reason": f"장마감 시드 확보 익절 (+{close_liquidity_take_profit_pct:.2f}% 기준)",
                            "order_qty": position_qty,
                            "ignore_jackpot_soft_guard": True,
                        })
                    elif overnight_policy.get("eligible"):
                        signal.update({
                            "action": "HOLD",
                            "reason": overnight_policy.get("reason", "종가 강도 유지로 오버나잇 보유"),
                            "order_qty": 0,
                        })
                    else:
                        # Risk exit: the jackpot soft guard and the fee guard used
                        # to turn this into HOLD, so weak positions were carried.
                        signal.update({
                            "action": "SELL_FULL",
                            "reason": f"장마감 약세 정리: {overnight_policy.get('reason', '오버나잇 조건 미충족')}",
                            "order_qty": position_qty,
                            "ignore_jackpot_soft_guard": True,
                            "risk_exit": True,
                        })
                elif self._is_market_close_approaching(market) and strategy_id == "volume_breakout":
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": "거래량 돌파 장마감 평탄화 (오버나잇 미보유)",
                        "order_qty": position_qty,
                        "risk_exit": True,
                    })
                elif self._is_us_market(market) and str(strategy_id).startswith("us_") and self._is_market_close_approaching(market):
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": "미장 단타 장마감 평탄화 (백테스트와 동일하게 오버나잇 미보유)",
                        "order_qty": position_qty,
                        "risk_exit": True,
                    })
                elif stop_loss_enabled and stop_loss_price > 0 and current_price <= stop_loss_price:
                    signal.update({
                        "action": "SELL_STOP_LOSS",
                        "reason": "사용자 지정 손절가 확인",
                        "order_qty": position_qty,
                        "stop_loss_hit": True,
                    })
                elif auto_stop_hit:
                    signal.update({
                        "action": "SELL_STOP_LOSS",
                        "reason": f"자동 손절가 확인 (평단가 -{stop_loss_pct_val}%)",
                        "order_qty": position_qty,
                    })
                elif manual_sell_enabled and manual_sell_target_price > 0 and current_price >= manual_sell_target_price:
                    signal.update({
                        "action": "SELL_MANUAL",
                        "reason": "사용자 지정 판매가 도달",
                        "order_qty": position_qty,
                        "manual_target_hit": True,
                    })
                elif overnight_grace_active:
                    signal.update({
                        "action": "HOLD",
                        "reason": f"오버나잇 보유 종목 시초 추세 확인 중 ({minutes_since_open}분 / {overnight_open_grace_minutes}분)",
                        "order_qty": 0,
                    })
                elif strategy_id == "vrev" and current_price >= jackpot:
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": f"목표 수익 {jackpot_pct_val}% 달성 전량 청산",
                        "order_qty": position_qty,
                    })
                elif strategy_id == "vrev" and not self._is_us_market(market) and current_price >= jackpot_soft_exit_guard and self._reservation_rearm_ready(state):
                    # 잭팟가 근처에서는 soft exit보다 잭팟 예약을 우선한다.
                    signal.update({
                        "action": "PRE_SELL_JACKPOT",
                        "reason": f"잭팟가 ₩{round(jackpot):,} 근접 — 사전 지정가 예약 우선",
                        "order_qty": position_qty,
                        "pre_sell_price": round(jackpot),
                    })
                elif strategy_id == "vrev" and bb_upper_live > 0 and current_price >= bb_upper_live and current_price >= avg_price:
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": "볼린저 밴드 상단 저항 도달 익절",
                        "order_qty": position_qty,
                    })
                elif strategy_id == "vrev" and rsi_live >= rsi_exit_overbought and current_price >= avg_price:
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": f"RSI {rsi_live:.0f} 과매수 구간 익절",
                        "order_qty": position_qty,
                    })
                elif strategy_id == "vrev" and current_price >= recent_target:
                    signal.update({
                        "action": "SELL_RECENT",
                        "reason": "최근 레이어 방어 청산",
                        "order_qty": chunk_qty,
                    })
                elif strategy_id == "vrev" and state.get("buy2_used") and current_price >= rescue_target:
                    signal.update({
                        "action": "SELL_RESCUE",
                        "reason": "구조 복구 구간 부분 청산",
                        "order_qty": chunk_qty,
                    })
                elif strategy_id == "vrev" and self._is_market_close_approaching(market) and close_liquidity_take_profit_price > 0 and current_price >= close_liquidity_take_profit_price:
                    signal.update({
                        "action": "SELL_FULL",
                        "reason": f"장마감 시드 확보 익절 (+{close_liquidity_take_profit_pct:.2f}% 기준)",
                        "order_qty": position_qty,
                        "ignore_jackpot_soft_guard": True,
                    })
                elif strategy_id == "volume_breakout" and breakout_exit:
                    signal.update({
                        "action": breakout_exit["action"],
                        "reason": breakout_exit["reason"],
                        "order_qty": position_qty,
                        "risk_exit": breakout_exit["risk_exit"],
                    })
                elif strategy_id in self._US_EXIT_LEVELS:
                    # ── US 전략 공통 청산 로직: 각 전략 백테스트와 같은 익절/손절 ──
                    # Live exits used +5% / -8% (and a +3% partial that never
                    # fired) for every US strategy, while each backtest — what
                    # training validated — exits fully at its own levels.
                    tp_pct, sl_pct = self._us_exit_levels(strategy_id, profile)
                    us_high_stop_pct = self._safe_float(profile.get("high_stop_pct", 20.0), 20.0)
                    intraday_high = self._safe_float(bar.get("high", current_price), current_price)
                    high_stop_price = intraday_high * (1 - us_high_stop_pct / 100) if intraday_high > 0 else 0
                    stop_price = self._round_usd_price(avg_price * (1 - sl_pct / 100))
                    rule_exit = self._us_rule_exit(strategy_id, profile, session, state, avg_price, current_price)

                    if rule_exit:
                        signal.update({"action": "SELL_STOP_LOSS" if current_price < avg_price else "SELL_FULL",
                                       "reason": rule_exit, "order_qty": position_qty})
                    elif stop_price > 0 and current_price <= stop_price:
                        signal.update({"action": "SELL_STOP_LOSS", "reason": f"손절 -{sl_pct:g}% (${stop_price:.2f})", "order_qty": position_qty})
                    elif high_stop_price > 0 and current_price <= high_stop_price:
                        signal.update({"action": "SELL_STOP_LOSS", "reason": f"고점 대비 -{us_high_stop_pct:.0f}% 손절 (고점 ${intraday_high:.2f})", "order_qty": position_qty})
                    elif current_price >= avg_price * (1 + tp_pct / 100):
                        signal.update({"action": "SELL_FULL", "reason": f"목표 +{tp_pct:g}% 달성 전량 청산", "order_qty": position_qty})

        if strategy_id == "vrev" and signal.get("action") in ["SELL_FULL", "SELL_RECENT", "SELL_RESCUE"] and current_price > 0:
            if bool(signal.get("ignore_jackpot_soft_guard", False)) is False and current_price < jackpot_soft_exit_guard:
                prev_reason = signal.get("reason", "")
                signal.update({
                    "action": "HOLD",
                    "reason": f"잭팟 우선 홀드 — ₩{round(current_price):,}는 잭팟 방어선 ₩{round(jackpot_soft_exit_guard):,} 미만 (현재 {prev_reason})",
                    "order_qty": 0,
                })

        # 수수료 손익분기 체크 — 수수료만 나가는 매도 방지 (손절 제외)
        # 매수·매도 수수료 0.015%씩 + 주식 매도 시 증권거래세 0.18% (ETF·ETN 면제)
        fee_name = name or state.get("name", "")
        # Risk exits (close-rule clean-up, failed breakout) cut a loss on purpose;
        # the profit floor must not turn them back into HOLD.
        if signal["action"].startswith("SELL") and "STOP" not in signal["action"] and signal["action"] != "SELL_MANUAL" and not signal.get("risk_exit") and avg_price > 0 and current_price > 0:
            sell_qty_for_check = min(position_qty, max(1, self._safe_int(signal.get("order_qty", position_qty), position_qty)))
            min_exit_fee_multiple = max(1.0, self._safe_float(profile.get("min_exit_fee_multiple", 2.0), 2.0))
            if self._is_us_market(market):
                # USD position: KIS US fees (0.25% a side + SEC fee) and the
                # KRW floor converted. The won floor and Korean fees used to be
                # compared with dollar profits, which blocked US take-profits.
                fee_buy = self._safe_float(profile.get("commission_bps", 25.0), 25.0) / 10000
                fee_sell = (self._safe_float(profile.get("sell_commission_bps", 25.0), 25.0) / 10000
                            + self._safe_float(profile.get("sec_fee_per_million_usd", 8.0), 8.0) / 1_000_000)
                break_even = avg_price * (1 + fee_buy) / (1 - fee_sell)
                usd_krw = self._usd_krw_rate()
                floor_krw = max(0.0, self._safe_float(profile.get("min_exit_net_profit_krw", 500), 500))
                min_exit_net_profit = round(floor_krw / usd_krw, 2) if usd_krw > 0 else 0.0
                est_total_fee = round((avg_price * fee_buy + current_price * fee_sell) * sell_qty_for_check, 2)
                est_net_profit = round((current_price - avg_price) * sell_qty_for_check - est_total_fee, 2)
                fee_based_min_profit = round(est_total_fee * min_exit_fee_multiple, 2)
                money = lambda value: f"${value:,.2f}"
            else:
                break_even = self._break_even_price(avg_price, symbol, fee_name)
                min_exit_net_profit = max(0, round(self._safe_float(profile.get("min_exit_net_profit_krw", 500), 500)))
                est_net_profit = round(self._estimate_exit_net_profit(avg_price, current_price, sell_qty_for_check, symbol, fee_name))
                est_total_fee = round(self._estimate_exit_total_fee(avg_price, current_price, sell_qty_for_check, symbol, fee_name))
                fee_based_min_profit = round(est_total_fee * min_exit_fee_multiple)
                money = lambda value: f"₩{round(value):,}"
            required_min_profit = max(min_exit_net_profit, fee_based_min_profit)
            if current_price < break_even:
                prev_reason = signal["reason"]
                signal.update({
                    "action": "HOLD",
                    "reason": f"수수료 손익분기 미달 — {money(break_even)} 이상 도달 후 매도 가능 (현재 {prev_reason})",
                    "order_qty": 0,
                })
            elif required_min_profit > 0 and est_net_profit < required_min_profit:
                prev_reason = signal["reason"]
                signal.update({
                    "action": "HOLD",
                    "reason": f"미세 익절 보류 — 예상 순이익 {money(est_net_profit)} < 최소 {money(required_min_profit)} (수수료 {money(est_total_fee)}×{min_exit_fee_multiple:.1f}, 현재 {prev_reason})",
                    "order_qty": 0,
                })

        if not self._is_us_market(market) and signal["action"].startswith("BUY"):
            if str(session.get("date", "") or "")[:10] != self._now().strftime("%Y-%m-%d"):
                # When the KIS minute fetch fails, the Yahoo fallback (about 20
                # minutes late) can still end on yesterday's session early in
                # the day: its ~380 bars passed the warm-up check and its anchor
                # was the close from two days ago.
                signal.update(action="HOLD", order_qty=0, reason="오늘 분봉 미수신: 신규 진입 대기")
            elif self._safe_int(bar.get("indicator_bar_count", 0), 0) < 20 or bar.get("intraday_unavailable"):
                signal.update(action="HOLD", order_qty=0, reason="지표 워밍업 대기: 실제 분봉 최소 20개 필요")
            elif prev_close <= 0 or session.get("prev_close_confirmed") is False:
                signal.update(action="HOLD", order_qty=0, reason="전일 종가 미확인: 신규 진입 대기")

        # HOLD 상태일 때 이유를 문맥에 맞게 갱신 — 자동매매 결과 패널에서 원인 파악 가능하도록
        if signal["action"] == "HOLD":
            hold_reason = str(signal.get("reason", "") or "")
            if hold_reason not in ["", "현재 실행할 신호가 없습니다."]:
                pass
            elif position_qty > 0 and avg_price > 0:
                pnl_pct = round((current_price - avg_price) / avg_price * 100, 2) if avg_price > 0 else 0
                if self._is_us_market(market):
                    # A US position is in dollars: "₩2 남음" meant about $2, and
                    # the target is the strategy's own take-profit level.
                    take_profit = (self._us_exit_levels(strategy_id, profile)[0] if strategy_id in self._US_EXIT_LEVELS
                                   else self._safe_float(profile.get("jackpot_take_profit_pct", 2.0), 2.0))
                    gap_to_target = avg_price * (1 + take_profit / 100) - current_price
                    signal["reason"] = f"보유 중 ({pnl_pct:+.2f}%) 목표가(+{take_profit:g}%)까지 ${gap_to_target:,.2f} 남음"
                else:
                    gap_to_jackpot = round(avg_price * (1 + float(profile.get("jackpot_take_profit_pct", 2.0)) / 100) - current_price)
                    signal["reason"] = f"보유 중 ({pnl_pct:+.2f}%) 잭팟까지 ₩{gap_to_jackpot:,} 남음"
            elif reentry_cooldown.get("active"):
                signal["reason"] = reentry_cooldown.get("reason", "재진입 쿨다운 중")
            elif strategy_id == "vrev" and position_qty == 0 and state.get("buy1_used") == False and current_price <= buy1_trigger and profit_reentry_guard_buy1.get("active"):
                signal["reason"] = profit_reentry_guard_buy1.get("reason", "익절 직후 재진입 가격 확인 중")
            elif strategy_id == "vrev" and state.get("buy2_used") == False and current_price <= buy2_trigger and profit_reentry_guard_buy2.get("active"):
                signal["reason"] = profit_reentry_guard_buy2.get("reason", "익절 직후 재진입 가격 확인 중")
            else:
                signal["reason"] = "진입 대기 중"

        if self._is_us_market(market) and signal["action"].startswith("BUY") and buy_budget <= 0:
            reason = "USD 주문가능금액 기준 매수 예산이 0이라 신규 진입을 중단했습니다."
            if self._safe_float(budget_context.get("usd_krw", 0), 0) <= 0:
                reason = "USD 환율/해외주식 주문가능금액을 확인할 수 없어 신규 진입을 중단했습니다."
            signal.update({
                "action": "HOLD",
                "reason": reason,
                "order_qty": 0,
            })

        feature_snapshot = {
            "price": round(current_price, 4),
            "anchor_price": round(anchor, 4),
            "ma_fast": round(self._safe_float(bar.get("ma_fast", 0), 0), 4),
            "ma_slow": round(self._safe_float(bar.get("ma_slow", 0), 0), 4),
            "ma_trend": round(self._safe_float(bar.get("ma_trend", 0), 0), 4),
            "rsi14": round(self._safe_float(bar.get("rsi14", 0), 0), 4),
            "macd": round(self._safe_float(bar.get("macd", 0), 0), 4),
            "macd_signal": round(self._safe_float(bar.get("macd_signal", 0), 0), 4),
            "macd_hist": round(self._safe_float(bar.get("macd_hist", 0), 0), 4),
            "volume_surge_ratio": round(self._safe_float(bar.get("volume_surge_ratio", 0), 0), 4),
            "intraday_range_pct": round(self._safe_float(bar.get("intraday_range_pct", 0), 0), 4),
            "gap_from_open_pct": round(self._safe_float(bar.get("gap_from_open_pct", 0), 0), 4),
            "vwap_gap_pct": round(self._safe_float(bar.get("vwap_gap_pct", 0), 0), 4),
            "bb_upper": round(self._safe_float(bar.get("bb_upper", 0), 0), 4),
            "bb_lower": round(self._safe_float(bar.get("bb_lower", 0), 0), 4),
            "event_filter": self.strategy._event_filter_snapshot(symbol, market=market),
        }
        state["last_price"] = round(current_price, 4)
        state["anchor_price"] = round(anchor, 4)
        state["last_signal_reason"] = signal.get("reason", "")
        return {
            "state": state,
            "signal": signal,
            "profile": profile,
            "bar": bar,
            "session": session,
            "feature_snapshot": feature_snapshot,
            "us_order_marks": us_marks,
        }

    def _selective_paper_signal(self, symbol, market, seed, name, strategy_id, sync_broker, allow_buy):
        if not _PAPER_MODE or market != 'KS' or getattr(self.struct.kis_api, 'is_real', None) is not False:
            raise ValueError('선택형 전략은 국내 모의투자 전용입니다.')
        rules = wiz.model('portal/trading/selective_strategy')
        if sync_broker:
            self._sync_broker_positions()
        state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
        if state.get('pending_buy_order_no'):
            self._sync_pending_buy(state, symbol, market)
            self._store_state(state)
        sessions = self.strategy._prepare_dataset(symbol, market='KS', period='5d', interval='5m')
        bar = rules.snapshot(sessions, self._now())
        budget = max(0, self._safe_float(seed, 0))*.3
        signal = rules.decide(strategy_id, bar, state, self._now(), budget, allow_buy=allow_buy)
        signal.update(price_source='confirmed_5m_paper', strategy_name=self.strategy.strategy_spec(strategy_id)['name'],
                      budget_total=budget, buy_budget=budget, requested_seed_krw=seed,
                      position_qty=state.get('position_qty',0), avg_price=state.get('avg_price',0))
        state['last_signal_reason'] = signal['reason']
        state['last_price'] = signal['current_price']
        # Existing execute_live owns broker submission, pending-fill tracking,
        # policy/lock checks and history. Do not manufacture local fills here.
        return dict(state=state, signal=signal, profile=self._profile_for(symbol,strategy_id,market),
                    bar=bar, session=sessions[-1], feature_snapshot={k:bar[k] for k in
                        ('timestamp','ema20','ema50','rsi14','vwap','volume_surge_ratio','common','breakout','pullback')})

    def analysis_allowed(self, symbol):
        if self._is_infinite_buy_symbol(symbol, 'US'):
            return False
        policy = getattr(self.struct, 'order_policy', None)
        if policy is None:
            return bool(_PAPER_MODE)
        try:
            state = policy.read()
            return state.get('symbols', {}).get(str(symbol).strip().upper(), not _PAPER_MODE) is False
        except Exception:
            return False

    def signal_status(self, symbol, market="KS", seed=1000000, name="", strategy_id="vrev", sync_broker=True, allow_buy=True, current_price_override=0, view_only=False):
        if not self.analysis_allowed(symbol):
            return {'symbol': symbol, 'market': market, 'name': name or symbol,
                    'state': {}, 'signal': {'action': 'HOLD', 'qty': 0, 'reason': '보호 종목 · 단타 분석 제외'},
                    'runtime': {'issues': ['보호 종목 · 단타 분석 제외'], 'risk_status': 'LOCKED'},
                    'profile': {}, 'bar': {}, 'session': {}, 'analysis_excluded': True}
        try:
            payload = self._signal_from_state(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id, sync_broker=sync_broker, allow_buy=allow_buy, current_price_override=current_price_override)
            state = payload.get("state", {})
            signal = payload.get("signal", {})
            guardrails = self._guardrails(symbol, market, seed, state, signal, payload.get("session", {}), payload.get("bar", {}), payload.get("profile", {}), exit_only=not allow_buy, view_only=view_only)
            state["last_signal"] = signal.get("action", "HOLD")
            state["strategy_id"] = self.strategy._normalize_strategy(strategy_id)
            state["halt_reason"] = guardrails.get("issues", [""])[0] if guardrails.get("issues") else ""
            state["updated_at"] = self._timestamp()
            self._store_signal_state(state, payload.get("us_order_marks"))
            return {
                "symbol": symbol,
                "market": market,
                "name": state.get("name", name or self.strategy.symbol_name(symbol)),
                "state": state,
                "signal": signal,
                "profile": payload.get("profile", {}),
                "session": payload.get("session", {}),
                "bar": payload.get("bar", {}),
                "feature_snapshot": payload.get("feature_snapshot", {}),
                "runtime": {
                    "mode": guardrails.get("mode", "paper"),
                    "risk_status": guardrails.get("risk_status", "SAFE"),
                    "issues": guardrails.get("issues", []),
                    "warnings": guardrails.get("warnings", []),
                    "halt_reason": state.get("halt_reason", ""),
                    "recent_errors": self._recent_error_messages(state),
                    "recent_logs": self._load_runtime_logs()[-30:],
                    "connection": guardrails.get("connection", {}),
                    "portfolio": guardrails.get("portfolio", {}),
                    "daily_loss": guardrails.get("daily_loss", {}),
                    "exit_watch": self._exit_watch_payload(state, signal),
                },
            }
        except Exception as e:
            error_message = str(e)
            state = self._state_for(symbol, market=market, seed=seed, name=name, strategy_id=strategy_id)
            current_price = max(
                self._safe_float(state.get("last_price", 0), 0),
                self._safe_float(state.get("avg_price", 0), 0),
            )
            session_date = self._date_display(state.get("session_date", "")) or self._now().strftime("%Y%m%d")
            self._push_state_error(state, error_message)
            state["last_signal"] = "HOLD"
            state["halt_reason"] = error_message
            state["updated_at"] = self._timestamp()
            self._store_state(state)
            self._append_runtime_log("error", f"{symbol} 라이브 시그널 계산 실패: {error_message}", symbol=symbol, strategy_id=strategy_id, dedup_sec=300)
            signal = {
                "action": "HOLD",
                "reason": error_message,
                "order_qty": 0,
                "current_price": round(current_price, 4),
                "anchor_price": round(self._safe_float(state.get("anchor_price", current_price), current_price), 4),
                "buy1_trigger_pct": 0,
                "buy2_trigger_pct": 0,
                "buy1_trigger": 0,
                "buy2_trigger": 0,
                "avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
                "position_qty": self._safe_int(state.get("position_qty", 0), 0),
                "manual_sell_enabled": bool(state.get("manual_sell_enabled", False)),
                "manual_sell_target_price": round(self._safe_float(state.get("manual_sell_target_price", 0), 0), 4),
                "stop_loss_enabled": bool(state.get("stop_loss_enabled", False)),
                "stop_loss_price": round(self._safe_float(state.get("stop_loss_price", 0), 0), 4),
                "auto_stop_price": round(self._safe_float(signal.get("auto_stop_price", 0), 0), 4),
                "stop_touch_price": round(self._safe_float(signal.get("stop_touch_price", 0), 0), 4),
                "break_even_price": round(self._safe_float(signal.get("break_even_price", 0), 0), 4),
                "price_source": "error_fallback",
                "session_date": session_date,
                "strategy_id": self.strategy._normalize_strategy(strategy_id),
                "strategy_name": self.strategy.strategy_spec(strategy_id).get("name", strategy_id),
            }
            return {
                "symbol": symbol,
                "market": market,
                "name": state.get("name", name or self.strategy.symbol_name(symbol)),
                "state": state,
                "signal": signal,
                "profile": self._profile_for(symbol, strategy_id=strategy_id),
                "session": {"date": session_date, "prev_close": self._safe_float(state.get("anchor_price", current_price), current_price), "bars": []},
                "bar": {"close": current_price, "price_source": "error_fallback", "intraday_unavailable": True},
                "feature_snapshot": {},
                "runtime": {
                    "mode": "degraded",
                    "risk_status": "HALT",
                    "issues": [error_message],
                    "warnings": [],
                    "halt_reason": error_message,
                    "recent_errors": self._recent_error_messages(state),
                    "recent_logs": self._load_runtime_logs()[-30:],
                    "connection": self.check_kis_connection(),
                    "portfolio": self.portfolio_usage(),
                    "daily_loss": self.daily_loss_status(requested_seed=seed, market=market),
                    "exit_watch": self._exit_watch_payload(state, signal),
                },
            }

    def check_kis_connection(self):
        """KIS API 연동 상태 확인"""
        try:
            kis = self.struct.kis_api
            if not kis.app_key or not kis.app_secret:
                return {"connected": False, "message": "KIS API 키가 설정되지 않았습니다. 설정 > KIS API에서 등록해주세요."}
            if not kis.account_no:
                return {"connected": False, "message": "KIS 계좌번호가 설정되지 않았습니다."}
            return {"connected": True, "message": "KIS API 연동 완료", "is_real": kis.is_real, "account": kis.account_prefix + "-" + kis.account_suffix}
        except Exception as e:
            return {"connected": False, "message": f"KIS API 연동 오류: {str(e)}"}

    def _append_order(self, state, action, qty, price, order, strategy_id="vrev", reason="", status="", filled_qty=0, filled_price=0):
        orders = list(state.get("orders", []) or [])[-19:]
        orders.append({
            "timestamp": self._timestamp(),
            "action": action,
            "qty": int(qty),
            "price": round(float(price), 4),
            "order_no": order.get("order_no", ""),
            "order_type": order.get("order_type", "MARKET"),
            "exchange": order.get("exchange", ""),
            "market_session": order.get("market_session", ""),
            "ord_dvsn": order.get("ord_dvsn", ""),
            "org_branch_no": order.get("org_branch_no", ""),
            "strategy_id": self.strategy._normalize_strategy(strategy_id),
            "reason": reason,
            "status": str(status or "").upper(),
            "filled_qty": max(0, self._safe_int(filled_qty, 0)),
            "filled_price": round(max(0.0, self._safe_float(filled_price, 0)), 4),
        })
        state["orders"] = orders
        if str(action or "").upper().startswith("BUY") and state.get("flat_after_exit_at"):
            # A new entry ends the previous flat exit's re-adoption grace: the
            # balance may now list shares we really hold, and the grace keys
            # on position_qty, which a lagging balance can zero meanwhile.
            state["flat_after_exit_at"] = 0

    def _safe_json_dumps(self, payload):
        try:
            return json.dumps(payload or {}, ensure_ascii=False)
        except Exception:
            try:
                return json.dumps(str(payload), ensure_ascii=False)
            except Exception:
                return "{}"

    def _compact_runtime_meta(self, status=None, extra=None):
        status = status or {}
        signal = status.get("signal", {}) if isinstance(status, dict) else {}
        runtime = status.get("runtime", {}) if isinstance(status, dict) else {}
        state = status.get("state", {}) if isinstance(status, dict) else {}
        bar = status.get("bar", {}) if isinstance(status, dict) else {}
        feature_snapshot = status.get("feature_snapshot", {}) if isinstance(status, dict) else {}
        payload = {
            "action": signal.get("action", "HOLD"),
            "reason": signal.get("reason", ""),
            "risk_status": runtime.get("risk_status", "SAFE"),
            "issues": runtime.get("issues", []),
            "warnings": runtime.get("warnings", []),
            "current_price": round(self._safe_float(signal.get("current_price", 0), 0), 4),
            "buy1_trigger": round(self._safe_float(signal.get("buy1_trigger", 0), 0), 4),
            "buy2_trigger": round(self._safe_float(signal.get("buy2_trigger", 0), 0), 4),
            "order_qty": self._safe_int(signal.get("order_qty", 0), 0),
            "position_qty": self._safe_int(state.get("position_qty", 0), 0),
            "avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
            "manual_sell": bool(state.get("manual_sell_enabled", False)),
            "manual_sell_target": round(self._safe_float(state.get("manual_sell_target_price", 0), 0), 4),
            "stop_loss": bool(state.get("stop_loss_enabled", False)),
            "stop_loss_price": round(self._safe_float(state.get("stop_loss_price", 0), 0), 4),
            "auto_stop_price": round(self._safe_float(signal.get("auto_stop_price", 0), 0), 4),
            "stop_touch_price": round(self._safe_float(signal.get("stop_touch_price", 0), 0), 4),
            "break_even_price": round(self._safe_float(signal.get("break_even_price", 0), 0), 4),
            "price_source": signal.get("price_source", ""),
            "evidence": {
                "strategy_id": signal.get("strategy_id", state.get("strategy_id", "vrev")),
                "reason": signal.get("reason", ""),
                "price_source": signal.get("price_source", bar.get("price_source", "")),
                "current_price": round(self._safe_float(signal.get("current_price", bar.get("close", 0)), 0), 4),
                "anchor_price": round(self._safe_float(signal.get("anchor_price", 0), 0), 4),
                "avg_price": round(self._safe_float(state.get("avg_price", 0), 0), 4),
                "rsi14": round(self._safe_float(bar.get("rsi14", feature_snapshot.get("rsi14", 0)), 0), 4),
                "vwap": round(self._safe_float(bar.get("vwap", feature_snapshot.get("vwap", 0)), 0), 4),
                "volume": self._safe_int(bar.get("volume", feature_snapshot.get("volume", 0)), 0),
                "risk_status": runtime.get("risk_status", "SAFE"),
                "issues": list(runtime.get("issues", []) or []),
                "warnings": list(runtime.get("warnings", []) or []),
            },
        }
        if isinstance(extra, dict):
            payload.update(extra)
        return payload
    
    @staticmethod
    def _fill_incomplete(fill, exec_qty, exec_price, qty):
        """True while the immediate fill check has not seen the whole order.

        11-09/11-10 PAPER: market sells of 1,262 (114800), 535 (251340) and 29
        (122630) shares were read 1-2 s after submission with 1, 1 and 25
        shares filled. That partial cumulative fill was booked as the final
        trade, so trade_log kept 1 share (-16 KRW instead of -20,193) and the
        unsold-looking remainder was sold again ("잔고내역이 없습니다"). Only
        paper_selective_* strategies waited for the rest. A partial fill now
        stays pending for every strategy until the broker reports it final.
        """
        status = str((fill or {}).get("status", "") or "").upper()
        return exec_qty <= 0 or exec_price <= 0 or exec_qty < qty or status in ("OPEN", "PARTIAL")

    @staticmethod
    def _pending_order_message(symbol, action, qty, seen_qty=0):
        if 0 < seen_qty < qty:
            return f"{symbol} {action} 주문 접수 · 즉시 조회 {seen_qty}/{qty}주 체결 · 최종 체결 확인 대기"
        return f"{symbol} {action} 주문 접수 · 체결 확인 대기"

    def _trade_log_has_fill(self, order_no, symbol="", side="", since=""):
        """True once trade_log holds an executed row for this order number.

        The verifier sums every non-pending row of an order, so the delayed
        fill confirmation (signal sync or reconciliation, whichever sees it
        first) must be written only once. KIS numbers orders per day, so a
        row of another symbol, side or an earlier day is not this order."""
        order_no = str(order_no or "").strip()
        if not order_no:
            return False
        symbol = str(symbol or "").strip().upper()
        side = str(side or "").strip().upper()
        since = str(since or "")[:10]
        try:
            db = self.struct.db("trade_log")
            for number in {order_no, self._normalized_order_no(order_no)} - {""}:
                for row in db.rows(order_no=number) or []:
                    action = str(row.get("action", "") or "").upper()
                    event = str(row.get("event_type", "") or "").upper()
                    if action in ("PENDING", "ERROR", "") or event.endswith(("_PENDING", "_ERROR")):
                        continue
                    row_symbol = str(row.get("symbol", "") or "").strip().upper()
                    if symbol and row_symbol and row_symbol != symbol:
                        continue
                    if side and action != side:
                        continue
                    if since and str(row.get("created", "") or "")[:10] and str(row.get("created", ""))[:10] < since:
                        continue
                    if self._safe_int(row.get("filled_qty", 0), 0) > 0:
                        return True
        except Exception:
            return False
        return False

    def _resolve_domestic_fill(self, symbol, side, order, fallback_price=0, fallback_qty=0):
        order_no = str((order or {}).get("order_no", "") or "")
        side = str(side or "").upper()
        if order_no == "":
            return {
                "filled_price": 0,
                "filled_qty": 0,
                "status": "ACCEPTED_UNVERIFIED",
            }
        try:
            fills = self._broker().get_domestic_fills_today(symbol)
        except Exception:
            fills = []
        for fill in fills or []:
            if not self._same_order_no(fill.get("order_no", ""), order_no):
                continue
            if (order or {}).get('exchange') and fill.get('exchange') != order['exchange']:
                continue
            if str(fill.get("side", "") or "").upper() != side:
                continue
            return {
                "filled_price": self._safe_float(fill.get("filled_price", fallback_price), fallback_price),
                "filled_qty": self._safe_int(fill.get("filled_qty", fallback_qty), fallback_qty),
                "status": str(fill.get("status", "") or "UNKNOWN"),
            }
        return {
            "filled_price": 0,
            "filled_qty": 0,
            "status": "ACCEPTED_UNVERIFIED",
        }

    def _log_order_pending(self, symbol, intended_action, qty, price, order, message, strategy_id="vrev", runtime=None, name="", market="KS"):
        """Persist broker acceptance without representing it as a fill."""
        market = self._market_key(market=market, symbol=symbol)
        intended_action = str(intended_action or "ORDER").upper()
        payload = {
            "symbol": symbol,
            "market": market,
            "name": name or self.strategy.symbol_name(symbol),
            "action": f"{intended_action}_PENDING",
            "intended_action": intended_action,
            "execution_status": "ACCEPTED_UNVERIFIED",
            "strategy_id": strategy_id,
            "qty": self._safe_int(qty, 0),
            "price": round(self._safe_float(price, 0), 4),
            "order": order or {},
            "runtime": runtime or {},
            "message": message,
        }
        try:
            self.struct.db("trade_log").insert({
                "cycle_id": f"daytrade:{market.lower()}:{symbol}",
                "symbol": symbol,
                "event_type": f"{self._dt_event_type(action=intended_action, market=market, symbol=symbol)}_PENDING",
                "action": "PENDING",
                "order_no": str((order or {}).get("order_no", "") or ""),
                "order_price": self._safe_float(price, 0),
                "order_qty": self._safe_int(qty, 0),
                "filled_price": 0,
                "filled_qty": 0,
                "message": message,
                "raw_response": self._safe_json_dumps(payload),
            })
        except Exception as e:
            self._append_runtime_log("warning", f"{symbol} 주문 접수 로그 저장 실패: {str(e)}", symbol=symbol, strategy_id=strategy_id, market=market)

    def _log_execution(self, symbol, action, qty, price, order, message, strategy_id="vrev", runtime=None, name="", filled_price=None, filled_qty=None, breakout_meta=None):
        strategy_id = self.strategy._normalize_strategy(strategy_id)
        log_price = self._safe_float(filled_price, self._safe_float(price, 0))
        log_qty = self._safe_int(filled_qty, self._safe_int(qty, 0))

        runtime_payload = runtime or {}
        if breakout_meta:
            runtime_payload['breakout_meta'] = breakout_meta
        market = self._market_key(
            market=str((order or {}).get("market", "") or runtime_payload.get("market", "") or ""),
            symbol=symbol,
        )

        payload = {
            "symbol": symbol,
            "market": market,
            "name": name or self.strategy.symbol_name(symbol),
            "action": action,
            "strategy_id": strategy_id,
            "qty": log_qty,
            "price": round(log_price, 4),
            "order": order or {},
            "runtime": runtime_payload,
            "message": message,
        }
        try:
            db = self.struct.db("trade_log")
            db.insert({
                "cycle_id": f"daytrade:{market.lower()}:{symbol}",
                "symbol": symbol,
                "event_type": self._dt_event_type(action=action, market=market, symbol=symbol),
                "action": self._normalize_trade_action(action),
                "order_no": str((order or {}).get("order_no", "") or ""),
                "order_price": self._safe_float((order or {}).get("price", price), 0),
                "order_qty": self._safe_int((order or {}).get("qty", qty), 0),
                "filled_price": log_price,
                "filled_qty": log_qty,
                "message": message,
                "raw_response": self._safe_json_dumps(payload),
            })
        except Exception as e:
            self._append_runtime_log("warning", f"{symbol} 거래 로그 저장 실패: {str(e)}", symbol=symbol, strategy_id=strategy_id, market=market)
        self._append_runtime_log("info", message, symbol=symbol, strategy_id=strategy_id, meta=(runtime_payload or {}), market=market)

    def _log_order_failure(self, symbol, intended_action, qty, price, message, strategy_id="vrev", runtime=None, name="", market="KS"):
        """Persist a PAPER/LIVE broker rejection without pretending it filled."""
        market = self._market_key(market=market, symbol=symbol)
        intended_action = str(intended_action or "ORDER").upper()
        payload = {
            "symbol": symbol,
            "market": market,
            "name": name or self.strategy.symbol_name(symbol),
            "action": f"{intended_action}_ERROR",
            "intended_action": intended_action,
            "execution_status": "REJECTED",
            "strategy_id": strategy_id,
            "qty": self._safe_int(qty, 0),
            "price": round(self._safe_float(price, 0), 4),
            "runtime": runtime or {},
            "message": message,
        }
        try:
            self.struct.db("trade_log").insert({
                "cycle_id": f"daytrade:{market.lower()}:{symbol}",
                "symbol": symbol,
                "event_type": f"{self._dt_event_type(action=intended_action, market=market, symbol=symbol)}_ERROR",
                "action": "ERROR",
                "order_no": "",
                "order_price": self._safe_float(price, 0),
                "order_qty": self._safe_int(qty, 0),
                "filled_price": 0,
                "filled_qty": 0,
                "message": message,
                "raw_response": self._safe_json_dumps(payload),
            })
        except Exception as e:
            self._append_runtime_log("warning", f"{symbol} 주문 실패 로그 저장 실패: {str(e)}", symbol=symbol, strategy_id=strategy_id, market=market)

Model = DomesticDaytradeEngine
