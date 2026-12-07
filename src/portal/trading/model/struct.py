# =============================================================================
# Trading Package - Composite Struct (Singleton)
# =============================================================================
# 호출 예시:
#   trading = wiz.model("portal/trading/struct")
#   trading.broker_api.get_current_price("TQQQ")
#   trading.engine.run_cycle("TQQQ")
#   trading.db("trading_config").get(key="kis_app_key")
# =============================================================================

import datetime as _dt
import contextlib
import inspect
import json as _json
import os as _os
import sys as _sys
import threading
import time

_TIME = wiz.model("portal/trading/kst")
TRADING_MODE = str(_os.environ.get("TRADING_MODE", "PAPER") or "PAPER").strip().upper()
if TRADING_MODE not in ("PAPER", "LIVE"):
    raise RuntimeError("TRADING_MODE must be PAPER or LIVE")
PAPER_MODE = TRADING_MODE == "PAPER"
DAYTRADE_HARD_LOCKED = str(_os.environ.get("STOCK8_DAYTRADE_HARD_LOCK", "false")).lower() in ("1", "true", "yes", "on")
PAPER_DAYTRADE_FULL_ACCESS = PAPER_MODE and not DAYTRADE_HARD_LOCKED
# A fresh PAPER database starts with these automation switches OFF (OFF is no-op).
PAPER_AUTOMATION_DEFAULT_OFF_KEYS = (
    "auto_trade_enabled",
    "loc_auto_schedule_enabled",
    "auto_start_next_cycle_enabled",
    "daytrade_auto_enabled",
    "daytrade_exit_watch_enabled",
    "daytrade_us_auto_enabled",
    "daytrade_us_exit_watch_enabled",
)
DAYTRADE_LOCK_MESSAGE = "단타 기능은 현재 운영 안정화를 위해 완전히 봉인되어 있습니다."
DAYTRADE_ENABLE_KEYS = {
    "daytrade_feature_enabled",
    "daytrade_auto_enabled",
    "daytrade_exit_watch_enabled",
    "daytrade_us_auto_enabled",
    "us_daytrade_auto_enabled",
    "daytrade_us_exit_watch_enabled",
    "us_daytrade_exit_watch_enabled",
}

USER_SCOPED_CONFIG_KEYS = {
    "daytrade_feature_enabled", "daytrade_auto_enabled", "daytrade_exit_watch_enabled",
    "daytrade_us_auto_enabled", "daytrade_us_exit_watch_enabled", "us_daytrade_auto_enabled",
    "us_daytrade_exit_watch_enabled", "daytrade_default_seed", "daytrade_us_default_seed",
    "broker_provider",
    "kis_app_key",
    "kis_app_secret",
    "kis_account_no",
    "kis_account_suffix",
    "kis_is_real",
    "kis_access_token",
    "kis_token_expires",
    "kis_paper_app_key",
    "kis_paper_app_secret",
    "kis_paper_account_no",
    "kis_paper_access_token",
    "kis_paper_token_expires",
    "kis_paper_readiness_scope",
    "kis_paper_readiness_verified_at",
    "kis_paper_account_unavailable_at",
    "kis_paper_account_unavailable_reason",
    "kis_live_app_key",
    "kis_live_app_secret",
    "kis_live_account_no",
    "kis_live_access_token",
    "kis_live_token_expires",
    "kis_reservation_pending",
    "kis_reservation_unseen_receipts",
    "toss_client_id",
    "toss_client_secret",
    "toss_account_seq",
    "toss_account_no",
    "toss_access_token",
    "toss_token_expires",
    "fire_gate_bridge",
    "auto_trade_enabled",
    "loc_auto_schedule_enabled",
    "loc_buy_auto_schedule_last_date",
    "loc_auto_schedule_last_date",
    "loc_reservation_rebuild_attempts",
    "loc_reservation_rebuild_cooldown_until_ts",
    "loc_reservation_rebuild_cooldown_reason",
    "loc_reservation_verified_date",
    "loc_reservation_verified_version",
    "loc_reservation_verified_signature",
    "loc_reservation_verified_streak",
    "loc_reservation_verified_target",
    "loc_reservation_verified_complete",
    "loc_reservation_verified_last_at",
    "loc_reservation_verified_failure_reason",
    "default_division_count",
    "default_target_profit",
    "buy_commission_rate",
    "sell_commission_rate",
    "tax_rate",
    "sell_strategy",
    "buy_method",
    "sell_method",
    "crash_buy_enabled",
    "crash_buy_drop_pct",
    "crash_buy_ma_drop_pct",
    "crash_buy_ratio",
    "crash_buy_max_per_cycle",
    "onboarding_progress",
    "infinite_buy_star_sell_ratio",
    "infinite_buy_target_sell_pct",
}
USER_SCOPED_TABLES = {
    "etf_watchlist",
    "trading_cycle",
    "cycle_trade",
    "trade_log",
    "account_snapshot",
    "daily_trade_summary",
}
_CONFIG_MISSING = object()
_LOC_RESERVATION_START_HHMM = 1000
_LOC_RESERVATION_END_STANDARD_HHMM = 2320
_LOC_RESERVATION_END_SUMMER_HHMM = 2220
_LOC_RESERVATION_VERIFY_VERSION = "firegate-authoritative-v3"
_LOC_RESERVATION_PROCESS_LOCK = _sys.__dict__.setdefault('_stock8_loc_reservation_process_lock', threading.Lock())
# 10-22 coin automation (admin only, LIVE process only; see coin_engine.py).
COIN_HARD_LOCKED = str(_os.environ.get("STOCK8_COIN_HARD_LOCK", "false")).lower() in ("1", "true", "yes", "on")
_COIN_POLICY_KEY = "coin_policy_v1"
_COIN_WORKER_KEY = "_stock8_live_coin_worker"
_COIN_WORKER_LOCK = _sys.__dict__.setdefault("_stock8_live_coin_worker_lock", threading.Lock())
_COIN_POLICY_LOCK = _sys.__dict__.setdefault("_stock8_coin_policy_lock", threading.RLock())
_PAPER_WORKER_OWNER_KEY = "paper_worker_owner_user_id"
# 10-24 coin alerts (Discord) and heartbeat (healthchecks.io); see notifier.py.
_COIN_ALERT_EVENTS = {
    "COIN_BUY": "🟢 매수", "COIN_SELL": "🔴 매도", "COIN_EXTERNAL_SELL": "⚠️ 직접 매도 감지",
    "COIN_BUY_ERROR": "❗ 매수 실패", "COIN_SELL_ERROR": "❗ 매도 실패", "COIN_ORDER_CANCELLED": "❗ 주문 취소",
    "COIN_HALT": "⛔ 신규 진입 중단", "COIN_RESUME": "▶️ 신규 진입 재개",
    "COIN_SHADOW_BUY": "🟢 [모의] 매수", "COIN_SHADOW_SELL": "🔴 [모의] 매도",
    "COIN_SKIP_BELOW_STOP": "⏭️ 진입 건너뜀",
}
_COIN_HEARTBEAT_SEC = 300
_COIN_ERROR_ALERT_AFTER = 3
# 10-23 US daily trend hold (PAPER process only; see us_trend_hold.py).
_USTH_POLICY_KEY = "us_trend_hold_policy_v1"
_USTH_WORKER_KEY = "_stock8_paper_us_trend_hold_worker"
_USTH_WORKER_LOCK = _sys.__dict__.setdefault("_stock8_paper_us_trend_hold_worker_lock", threading.Lock())
# 12-07 worker watchdog (worker_watchdog.py decides; one thread per process).
_WATCHDOG_KEY = "_stock8_worker_watchdog"
_WATCHDOG_LOCK = _sys.__dict__.setdefault("_stock8_worker_watchdog_lock", threading.Lock())
_LIVE_POLICY_WORKERS_KEY = "_stock8_live_policy_workers"
_PAPER_WORKER_STATE_PREFIX = "_trading_daytrade_worker_state:paper:"
# wiz.model() executes this module again, so a class attribute lock is a new
# lock per Struct class. Worker start/restart must share one per process.
_STRUCT_WORKER_LOCK = _sys.__dict__.setdefault("_stock8_struct_worker_lock", threading.Lock())


def _worker_watchdog_enabled():
    """STOCK8_WORKER_WATCHDOG=off turns off the watchdog thread and the
    restart of an ended LIVE dispatcher (the pre-12-07 behaviour)."""
    value = str(_os.environ.get("STOCK8_WORKER_WATCHDOG", "on") or "on").strip().lower()
    return value not in ("0", "false", "off", "no")
# Heartbeat age that counts as "alive but no progress". Each loop stamps its
# heartbeat every pass (2-300 s apart, also while OFF or the market is
# closed); the margin covers one slow pass (exit watch, LOC, history reads).
# PAPER also stamps after every stage; its DB trim/VACUUM and FireGate sync
# stages run inside the loop and get paper_slow_task while they run.
_WATCHDOG_STALE_SEC = {"paper_worker": 600, "paper_slow_task": 1800, "dispatch": 900, "exit_ks": 600, "exit_us": 600,
                       "entry_ks": 1800, "entry_us": 1800, "verify": 600, "loc": 1200, "sync": 1800}
_WATCHDOG_JOB_LABELS = {"exit_ks": "실거래 국장 단타 청산", "entry_ks": "실거래 국장 단타 진입",
                        "exit_us": "실거래 미장 단타 청산", "entry_us": "실거래 미장 단타 진입",
                        "loc": "실거래 무한매수 LOC 예약", "sync": "실거래 무한매수 체결 동기화",
                        "verify": "실거래 거래 검증"}


class _UserScopedDb:
    """Session-aware guard for account/profile tables.

    Rows without user_id are treated as legacy owner rows. They remain visible to
    the admin account and to background legacy automation, but are hidden from
    regular users so a new signup cannot see the operator's portfolio.
    """

    def __init__(self, db, struct, table_name):
        self._db = db
        self._struct = struct
        self._table_name = table_name

    def __getattr__(self, name):
        return getattr(self._db, name)

    def _uid(self):
        return str(self._struct._current_user_id() or "").strip()

    def _is_admin(self, user_id):
        return bool(user_id and self._struct._current_user_is_admin(user_id))

    def _with_user(self, kwargs, user_id):
        scoped = dict(kwargs or {})
        scoped["user_id"] = str(user_id or "")
        return scoped

    def _control_keys(self, kwargs):
        controls = {}
        where = {}
        for key, value in (kwargs or {}).items():
            if key in ("orderby", "order", "page", "dump"):
                controls[key] = value
            else:
                where[key] = value
        return where, controls

    def _sort_and_limit(self, rows, controls):
        data = list(rows or [])
        orderby = controls.get("orderby")
        if orderby:
            reverse = str(controls.get("order", "ASC") or "ASC").upper() == "DESC"
            data.sort(key=lambda row: (row or {}).get(orderby), reverse=reverse)
        try:
            dump = int(float(controls.get("dump", 0) or 0))
        except Exception:
            dump = 0
        try:
            page = max(int(float(controls.get("page", 1) or 1)), 1)
        except Exception:
            page = 1
        if dump > 0:
            start = (page - 1) * dump
            data = data[start:start + dump]
        return data

    def _raw_get(self, **kwargs):
        try:
            return self._db.get(**kwargs)
        except Exception:
            return None

    def _raw_rows(self, **kwargs):
        try:
            return self._db.rows(**kwargs) or []
        except Exception:
            return []

    def get(self, **kwargs):
        uid = self._uid()
        if uid:
            row = self._raw_get(**self._with_user(kwargs, uid))
            if row:
                return row
            if self._is_admin(uid):
                return self._raw_get(**self._with_user(kwargs, ""))
            return None
        return self._raw_get(**self._with_user(kwargs, ""))

    def _raw_limit_controls(self, controls):
        """Controls for one scoped query, limited in SQL.

        The ORM applies `dump` only together with `page`, so rows(orderby=...,
        dump=N) read the whole table and was cut afterwards. Each query now
        fetches just enough rows to fill the requested page of the merge."""
        try:
            dump = int(float(controls.get("dump", 0) or 0))
            page = max(int(float(controls.get("page", 1) or 1)), 1)
        except Exception:
            return controls
        if dump <= 0 or not controls.get("orderby"):
            return controls
        return {**controls, "page": 1, "dump": page * dump}

    def rows(self, **kwargs):
        uid = self._uid()
        where, controls = self._control_keys(kwargs)
        raw_controls = self._raw_limit_controls(controls)
        if uid:
            rows = list(self._raw_rows(**{**self._with_user(where, uid), **raw_controls}))
            if self._is_admin(uid):
                seen = {str((row or {}).get("id", "")) for row in rows if (row or {}).get("id")}
                for row in self._raw_rows(**{**self._with_user(where, ""), **raw_controls}):
                    row_id = str((row or {}).get("id", "") or "")
                    if row_id and row_id in seen:
                        continue
                    if row_id:
                        seen.add(row_id)
                    rows.append(row)
            return self._sort_and_limit(rows, controls)
        if raw_controls is not controls and "page" not in controls:
            controls = {**controls, "page": 1}
        return self._raw_rows(**{**self._with_user(where, ""), **controls})

    def insert(self, data):
        row = dict(data or {})
        row.setdefault("user_id", self._uid())
        return self._db.insert(row)

    def _owned_row(self, row):
        uid = self._uid()
        owner = str((row or {}).get("user_id", "") or "").strip()
        if uid == "":
            return owner == ""
        if owner == uid:
            return True
        return owner == "" and self._is_admin(uid)

    def update(self, data, id=None, **kwargs):
        if id is not None:
            row = self._raw_get(id=id)
            if row and self._owned_row(row) is False:
                raise Exception("권한이 없는 데이터입니다.")
            return self._db.update(data, id=id)
        scoped = dict(kwargs or {})
        uid = self._uid()
        if uid and self._is_admin(uid) is False:
            scoped["user_id"] = uid
        elif uid == "":
            scoped["user_id"] = ""
        return self._db.update(data, id=id, **scoped)

    def delete(self, id=None, **kwargs):
        if id is not None:
            row = self._raw_get(id=id)
            if row and self._owned_row(row) is False:
                raise Exception("권한이 없는 데이터입니다.")
            return self._db.delete(id=id)
        scoped = dict(kwargs or {})
        uid = self._uid()
        if uid and self._is_admin(uid) is False:
            scoped["user_id"] = uid
        elif uid == "":
            scoped["user_id"] = ""
        return self._db.delete(id=id, **scoped)


def _kst_now():
    return _TIME.now()


def _normalize_kst_timestamp(value=""):
    text = str(value or "").strip()
    if text == "":
        return ""
    return _TIME.normalize(text)


def _loc_schedule_mark_done(result):
    if not isinstance(result, dict) or len(result) == 0:
        return False
    result = result or {}
    status = str(result.get("status", "") or "").lower()
    try:
        error_count = int(float(result.get("error_count", 0) or 0))
    except Exception:
        error_count = 0
    try:
        scheduled_count = int(float(result.get("scheduled_count", 0) or 0))
    except Exception:
        scheduled_count = 0
    try:
        already_scheduled_count = int(float(result.get("already_scheduled_count", 0) or 0))
    except Exception:
        already_scheduled_count = 0
    try:
        skipped_count = int(float(result.get("skipped_count", 0) or 0))
    except Exception:
        skipped_count = 0
    try:
        missing_count = int(float(result.get("missing_count", 0) or 0))
    except Exception:
        missing_count = 0
    expected_raw = result.get("expected_count", None)
    expected_count = None
    if expected_raw is not None:
        try:
            expected_count = int(float(expected_raw or 0))
        except Exception:
            expected_count = None
    try:
        satisfied_count = int(float(result.get("satisfied_count", scheduled_count + already_scheduled_count) or 0))
    except Exception:
        satisfied_count = scheduled_count + already_scheduled_count
    if status in ("error", "partial_error", "partial_pending") or error_count > 0 or skipped_count > 0 or missing_count > 0:
        return False
    if expected_count is not None:
        return satisfied_count >= expected_count
    if scheduled_count > 0 or already_scheduled_count > 0:
        return True
    return status not in ("error", "partial_error") and error_count <= 0


def _loc_result_int(result, key, default=0):
    try:
        return int(float((result or {}).get(key, default) or default))
    except Exception:
        return default


def _loc_result_new_order_count(*results):
    total = 0
    for result in results:
        total += _loc_result_int(result, "scheduled_count")
    return total


def _loc_result_verified_for_streak(result):
    result = result or {}
    status = str(result.get("status", "") or "").lower()
    if status != "completed":
        return False
    bad_keys = ("scheduled_count", "skipped_count", "error_count", "missing_count", "force_rebuild_count")
    if any(_loc_result_int(result, key) > 0 for key in bad_keys):
        return False
    expected_count = _loc_result_int(result, "expected_count")
    satisfied_count = _loc_result_int(result, "satisfied_count")
    if satisfied_count < expected_count:
        return False
    if expected_count > 0 and _loc_result_int(result, "already_scheduled_count") <= 0:
        return False
    return True


def _loc_expected_signature_rows(side, result):
    rows = []
    for item in (result or {}).get("expected", []) or []:
        try:
            price = round(float((item or {}).get("price", 0) or 0), 4)
        except Exception:
            price = 0.0
        try:
            qty = int(float((item or {}).get("order_qty", 0) or 0))
        except Exception:
            qty = 0
        rows.append({
            "side": side,
            "symbol": str((item or {}).get("symbol", "") or "").upper(),
            "exchange": str((item or {}).get("exchange", "NASD") or "NASD").upper(),
            "order_type": str((item or {}).get("order_type", "") or "").upper(),
            "price": price,
            "qty": qty,
        })
    rows.sort(key=lambda row: (row["side"], row["symbol"], row["exchange"], row["order_type"], row["price"], row["qty"]))
    return rows


def _loc_reservation_verification_signature(buy_result, sell_result):
    payload = {
        "buy": _loc_expected_signature_rows("BUY", buy_result),
        "sell": _loc_expected_signature_rows("SELL", sell_result),
        "buy_expected_count": _loc_result_int(buy_result, "expected_count"),
        "sell_expected_count": _loc_result_int(sell_result, "expected_count"),
    }
    return _json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loc_result_failure_reason(result, label):
    result = result or {}
    reasons = []
    status = str(result.get("status", "") or "").lower()
    if status and status != "completed":
        reasons.append(f"{label} status={status}")
    for key in ("scheduled_count", "skipped_count", "error_count", "missing_count", "force_rebuild_count"):
        value = _loc_result_int(result, key)
        if value > 0:
            reasons.append(f"{label} {key}={value}")
    expected_count = _loc_result_int(result, "expected_count")
    satisfied_count = _loc_result_int(result, "satisfied_count")
    if satisfied_count < expected_count:
        reasons.append(f"{label} satisfied={satisfied_count}/{expected_count}")
    if expected_count > 0 and _loc_result_int(result, "already_scheduled_count") <= 0 and _loc_result_int(result, "scheduled_count") <= 0:
        reasons.append(f"{label} broker_echo_missing")
    return ", ".join(reasons)


def _loc_schedule_problem_symbols(*results):
    symbols = []
    seen = set()

    def add(value):
        symbol = str(value or "").upper().strip()
        if not symbol or symbol in seen:
            return
        seen.add(symbol)
        symbols.append(symbol)

    def scan(value):
        if isinstance(value, dict):
            if "symbol" in value:
                add(value.get("symbol"))
            for nested_key in ("orders", "already_scheduled", "skipped", "errors", "missing", "buy", "sell"):
                scan(value.get(nested_key))
        elif isinstance(value, list):
            for item in value:
                scan(item)

    for result in results:
        scan(result)
    return symbols


def _loc_schedule_force_rebuild(*results):
    def scan(value):
        if isinstance(value, dict):
            if value.get("force_rebuild") is True:
                return True
            try:
                if int(float(value.get("force_rebuild_count", 0) or 0)) > 0:
                    return True
            except Exception:
                pass
            return any(scan(item) for item in value.values())
        if isinstance(value, (list, tuple, set)):
            return any(scan(item) for item in value)
        return False

    return any(scan(result) for result in results)


def _loc_result_all_missing_without_broker_signal(result):
    result = result or {}
    expected = _loc_result_int(result, "expected_count")
    if expected <= 0:
        return False
    return (
        _loc_result_int(result, "satisfied_count") == 0
        and _loc_result_int(result, "scheduled_count") == 0
        and _loc_result_int(result, "already_scheduled_count") == 0
        and _loc_result_int(result, "error_count") == 0
        and _loc_result_int(result, "missing_count") >= expected
    )


def _loc_schedule_key(now):
    if now.hour < 7:
        return (now - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    return now.strftime("%Y-%m-%d")


def _loc_hhmm_text(hhmm):
    return f"{int(hhmm) // 100:02d}:{int(hhmm) % 100:02d}"


def _nth_weekday(year, month, weekday, nth):
    day = _dt.date(year, month, 1)
    offset = (weekday - day.weekday()) % 7
    return day + _dt.timedelta(days=offset + (nth - 1) * 7)


def _us_summer_time_for_kst(now):
    try:
        from zoneinfo import ZoneInfo
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo("Asia/Seoul"))
        now_et = now.astimezone(ZoneInfo("America/New_York"))
        return bool(now_et.dst())
    except Exception:
        today = now.date()
        start = _nth_weekday(today.year, 3, 6, 2)
        end = _nth_weekday(today.year, 11, 6, 1)
        return start <= today < end


def _loc_reservation_cutoff_hhmm(now):
    return _LOC_RESERVATION_END_SUMMER_HHMM if _us_summer_time_for_kst(now) else _LOC_RESERVATION_END_STANDARD_HHMM


def _loc_reservation_window_label(now=None):
    now = now or _kst_now()
    return f"{_loc_hhmm_text(_LOC_RESERVATION_START_HHMM)}-{_loc_hhmm_text(_loc_reservation_cutoff_hhmm(now))} KST"


def _loc_reservation_next_start_label():
    return f"{_loc_hhmm_text(_LOC_RESERVATION_START_HHMM)} KST"


def _loc_reservation_window_state(now):
    hhmm = now.hour * 100 + now.minute
    cutoff = _loc_reservation_cutoff_hhmm(now)
    if hhmm < _LOC_RESERVATION_START_HHMM:
        return "before"
    if hhmm > cutoff:
        return "after"
    return "open"


def _loc_reservation_window_open(now):
    return _loc_reservation_window_state(now) == "open"


def _loc_reservation_bucket(now):
    return f"{_loc_schedule_key(now)}-{now.hour:02d}-{now.minute // 5}"


def _external_cycle_sync_window_open(now):
    return 8 <= int(now.hour) < 10


def _external_cycle_sync_verified(result):
    result = result or {}
    if result.get("verified") is True:
        return True
    status = str(result.get("status", "") or "").lower()
    if status != "completed":
        return False
    for key in ("error_count", "unresolved_count", "unverified_count"):
        try:
            if int(float(result.get(key, 0) or 0)) > 0:
                return False
        except Exception:
            return False
    return True

class Struct:
    # 클래스 레벨 캐시 — 싱글톤이므로 프로세스 수명 동안 유지
    _cfg: dict = {}
    _cfg_ready: bool = False
    _tables_initialized: bool = False   # 테이블 초기화 1회 전용
    _worker_started: bool = False
    _worker_thread = None
    _worker_lock = _STRUCT_WORKER_LOCK
    _worker_force_run: bool = False
    _worker_last_run_at: str = ""
    _worker_last_result: dict = {}
    _worker_engine_id: int = 0   # id(DaytradeEngine 클래스) - 코드 변경 감지용
    _worker_daytrade_id: int = 0 # id(Daytrade 클래스) - 추천/학습 코드 변경 감지용
    # KIS 잔고 인메모리 캐시 — exec() 재실행해도 클래스 변수는 유지됨
    _kis_balance_cache: dict = {}
    _kis_balance_cache_ts: float = 0.0
    _KIS_BALANCE_CACHE_TTL: float = 15.0
    # 분봉 스냅샷 인메모리 캐시 (종목별 현재가 + 분봉)
    _snapshot_cache: dict = {}
    _SNAPSHOT_CACHE_TTL: float = 12.0  # 12초

    def __init__(self):
        self.orm = wiz.model("portal/season/orm")

        # Sub-Struct 클래스 로드
        self._KisApi = wiz.model("portal/trading/struct/kis_api")
        self._TossApi = wiz.model("portal/trading/struct/toss_api")
        self._Engine = wiz.model("portal/trading/struct/engine")
        self._Strategy = wiz.model("portal/trading/struct/strategy")
        self._Daytrade = wiz.model("portal/trading/struct/daytrade")
        self._DaytradeEngine = None
        self._daytrade_model_id = 0
        self._daytrade_engine_model_id = 0
        self._kis_api_obj = None
        self._toss_api_obj = None
        self._engine_obj = None
        self._daytrade_obj = None

        # 테이블 자동 생성 + 스키마 마이그레이션
        # dev 모드에서 exec()로 재생성돼도 sys 모듈 속성은 살아남으므로 1회만 실행
        import sys as _sys, os as _os
        _init_key = f"_trading_struct_tables_ok_{_os.getpid()}"
        if not getattr(_sys, _init_key, False):
            self._init_tables()
            setattr(_sys, _init_key, True)
        self._migrate_schema()

        # 설정 캐시 초기 로드 (싱글톤이므로 최초 1회만 실행)
        if not Struct._cfg_ready:
            self._load_config_cache()
        self._seal_daytrade_runtime()
        self._encrypt_plain_secrets()
        self._initialize_paper_full_access()
        self._initialize_paper_watchlist()

        # 서버 상주형 단타 자동매매 워커 시작
        self._ensure_background_worker()

    def _encrypt_plain_secrets(self):
        """10-21: secret rows written before encryption at rest still hold
        plain text; re-save them once per process (see secret_box)."""
        if _sys.__dict__.get("_stock8_secrets_sealed"):
            return
        _sys.__dict__["_stock8_secrets_sealed"] = True
        try:
            db = self.orm.use("trading_config", module="trading")
            rows = db.rows(query=lambda m, q: q.where((m.is_secret == True) & (m.value != "")
                                                      & ~(m.value.startswith("enc:v1:"))), dump=5000)
            for row in rows or []:
                db.update({"value": row.get("value", ""), "is_secret": True}, id=row["id"])
            if rows:
                print(f"Stock8 encrypted {len(rows)} stored secret settings")
        except Exception as exc:
            print(f"Stock8 secret encryption skipped: {type(exc).__name__}")

    def _load_config_cache(self):
        """trading_config 전체를 한 번에 로드 — 수십 회 DB 쿼리를 0회로 줄임"""
        try:
            db = self.orm.use("trading_config", module="trading")
            rows = db.rows(dump=1000)
            Struct._cfg = {r["key"]: r["value"] for r in (rows or [])}
            Struct._cfg_ready = True
        except Exception:
            Struct._cfg = {}
            Struct._cfg_ready = False

    def _current_user_id(self):
        try:
            session = wiz.model("portal/season/session").use()
            return str(session.get("id", "") or "").strip()
        except Exception:
            return ""

    def _current_user_is_admin(self, user_id=None):
        try:
            user_id = str(user_id or self._current_user_id() or "").strip()
            if user_id == "":
                return False
            user = self.orm.use("user").get(id=user_id)
            role = str((user or {}).get("role", "") or "").lower()
            email = str((user or {}).get("email", "") or "").strip().lower()
            return role == "admin" or email == "gigukbyun@gmail.com"
        except Exception:
            return False

    def _is_user_scoped_config_key(self, key):
        return str(key or "") in USER_SCOPED_CONFIG_KEYS

    def _user_config_key(self, user_id, key):
        return f"user:{str(user_id or '').strip()}:{key}"

    def _lookup_config_value(self, storage_key, missing=_CONFIG_MISSING):
        """캐시/DB에서 실제 저장 키 기준으로 조회한다."""
        # WIZ model classes may live in different request/worker caches. Credentials
        # must reflect the committed database, never another instance's old value.
        if storage_key.startswith('user:') or storage_key.startswith(('kis_', 'toss_')):
            row = self.orm.use("trading_config", module="trading").get(key=storage_key)
            return row.get("value", "") if row else missing
        if not Struct._cfg_ready:
            self._load_config_cache()
        if storage_key in Struct._cfg:
            return Struct._cfg.get(storage_key, "")
        # 캐시 미스: DB 단건 조회 후 캐시 갱신
        try:
            db = self.orm.use("trading_config", module="trading")
            row = db.get(key=storage_key)
            if row is None:
                return missing
            value = row.get("value", "")
            Struct._cfg[storage_key] = value
            return value
        except Exception:
            return missing

    def _write_config_value(self, storage_key, value, description="", is_secret=False):
        now = _kst_now()
        try:
            db = self.orm.use("trading_config", module="trading")
            existing = db.get(key=storage_key)
            if existing:
                db.update({"value": str(value), "description": description, "is_secret": is_secret, "updated": now}, id=existing["id"])
            else:
                db.insert({"key": storage_key, "value": str(value), "description": description, "is_secret": is_secret, "created": now, "updated": now})
        except Exception as exc:
            raise RuntimeError("설정 저장 실패: DB 반영을 확인하지 못했습니다.") from exc
        Struct._cfg[storage_key] = str(value)

    def get_config(self, key, default=None):
        """캐시에서 config 읽기. 브로커/API 설정은 로그인 사용자별로 분리한다."""
        key = str(key or "")
        if self._is_user_scoped_config_key(key):
            user_id = self._current_user_id()
            if user_id:
                storage_key = self._user_config_key(user_id, key)
                scoped_value = self._lookup_config_value(storage_key, _CONFIG_MISSING)
                if scoped_value is not _CONFIG_MISSING:
                    return scoped_value

                if self._current_user_is_admin(user_id):
                    legacy_value = self._lookup_config_value(key, _CONFIG_MISSING)
                    if legacy_value is not _CONFIG_MISSING:
                        self._write_config_value(storage_key, legacy_value, f"User-scoped copy of {key}", key.endswith("_secret") or "token" in key or "key" in key or "account" in key)
                        return legacy_value
                return default

        value = self._lookup_config_value(key, _CONFIG_MISSING)
        if value is _CONFIG_MISSING:
            return default
        return value

    def set_config(self, key, value, description="", is_secret=False):
        """config 쓰기 → DB 반영 + 캐시 즉시 갱신"""
        key = str(key or "")
        if PAPER_MODE and key == "broker_provider":
            value = "kis"
        if DAYTRADE_HARD_LOCKED and key in DAYTRADE_ENABLE_KEYS:
            value = "false"
        storage_keys = [key]
        user_id = self._current_user_id() if self._is_user_scoped_config_key(key) else ""
        if user_id:
            storage_keys = [self._user_config_key(user_id, key)]
            if self._current_user_is_admin(user_id):
                storage_keys.append(key)
        for storage_key in storage_keys:
            self._write_config_value(storage_key, value, description, is_secret)

        if key in USER_SCOPED_CONFIG_KEYS:
            if key.startswith("kis_"):
                self._kis_api_obj = None
            if key.startswith("toss_"):
                self._toss_api_obj = None
            if key == "broker_provider":
                self._kis_api_obj = None
                self._toss_api_obj = None
        auto_keys = {
            "daytrade_auto_enabled",
            "daytrade_exit_watch_enabled",
            "daytrade_us_auto_enabled",
            "us_daytrade_auto_enabled",
            "daytrade_us_exit_watch_enabled",
            "us_daytrade_exit_watch_enabled",
            "loc_auto_schedule_enabled",
            "fire_gate_bridge",
        }
        if key in auto_keys and str(value).lower() == "true":
            self._ensure_background_worker()
            Struct._worker_force_run = True
            self._worker_state()["force_run"] = True

    @property
    def daytrade_hard_locked(self):
        return DAYTRADE_HARD_LOCKED

    @property
    def daytrade_lock_message(self):
        return DAYTRADE_LOCK_MESSAGE

    def _seal_daytrade_runtime(self):
        if DAYTRADE_HARD_LOCKED is False:
            return
        for key in DAYTRADE_ENABLE_KEYS:
            try:
                if str(Struct._cfg.get(key, "false") or "false").lower() != "false":
                    self.set_config(key, "false", description="Daytrade hard locked")
                else:
                    Struct._cfg[key] = "false"
            except Exception:
                Struct._cfg[key] = "false"

    def _initialize_paper_full_access(self):
        """Seed PAPER defaults once, while preserving later user toggles.

        11-09: PAPER keeps full feature access and limits, but every automation
        switch starts OFF. These are global rows the first (admin) user inherits,
        so ON defaults made a fresh PAPER account start trading as soon as its
        keys were saved. OFF is written explicitly because some readers treat a
        missing value as ON (loc_auto_schedule_enabled, US exit watch)."""
        if PAPER_DAYTRADE_FULL_ACCESS is False:
            return
        allocation_marker = "paper_dynamic_allocation_initialized_v1"
        if str(self.get_config(allocation_marker, "false") or "false").lower() != "true":
            allocation_defaults = {
                "daytrade_dynamic_allocation_enabled": "true",
                "daytrade_dynamic_base_ratio": "0.60",
                "daytrade_dynamic_min_ratio": "0.45",
                "daytrade_dynamic_max_ratio": "0.80",
            }
            for key, value in allocation_defaults.items():
                self._write_config_value(key, value, description="PAPER dynamic allocation default")
            self._write_config_value(allocation_marker, "true", description="PAPER dynamic allocation defaults applied")
        marker = "paper_full_access_initialized_v2"
        if str(self.get_config(marker, "false") or "false").lower() == "true":
            return
        defaults = {
            **{key: "false" for key in PAPER_AUTOMATION_DEFAULT_OFF_KEYS},
            "daytrade_feature_enabled": "true",
            "daytrade_daily_loss_halt_enabled": "true",
            "daytrade_daily_loss_limit_krw": "1000000",
            "daytrade_max_gross_exposure_ratio": "1.0",
            "daytrade_auto_max_symbols": "5",
            "daytrade_ks_auto_max_symbols": "5",
            "daytrade_us_auto_max_symbols": "5",
        }
        for key, value in defaults.items():
            # Do not start a worker halfway through Struct construction. The normal
            # constructor tail starts it once all PAPER defaults are persisted.
            self._write_config_value(key, value, description="PAPER full-access default")
        self._write_config_value(marker, "true", description="PAPER full-access defaults applied")

    def _initialize_paper_watchlist(self):
        """Activate existing PAPER auto targets once; later user toggles are preserved."""
        if PAPER_DAYTRADE_FULL_ACCESS is False:
            return
        marker = "paper_watchlist_auto_activated_v1"
        if str(self.get_config(marker, "false") or "false").lower() == "true":
            return
        try:
            db = self.orm.use("etf_watchlist", module="trading")
            for row in db.rows(dump=1000) or []:
                if str(row.get("cycle_mode", "auto") or "auto").lower() == "auto" and not bool(row.get("is_active", False)):
                    db.update({"is_active": True, "updated": _kst_now()}, id=row.get("id"))
        finally:
            self._write_config_value(marker, "true", description="PAPER watchlist auto targets activated")

    def _worker_state(self, owner=None):
        key = "_trading_daytrade_worker_state"
        if PAPER_MODE:
            # The loop reads its state under its owner's session; a restart
            # resume has no session and must store the thread under that key.
            key += ':paper:' + str(owner or self._current_user_id() or "")
        else:
            key += ':' + self.live_data_scope
        state = getattr(_sys, key, None)
        if isinstance(state, dict) is False:
            state = {
                "generation": 0,
                "engine_id": 0,
                "daytrade_model_id": 0,
                "thread": None,
                "force_run": False,
                "last_run_at": "",
                "last_result": {},
                "last_firegate_sync_at": "",
                "last_firegate_sync_ts": 0.0,
                "loc_async_thread": None,
                "loc_async_started_ts": 0.0,
                "loc_async_result": None,
            }
            setattr(_sys, key, state)
        return state

    def _callable_accepts_kwarg(self, func, kwarg):
        if callable(func) is False:
            return False
        try:
            signature = inspect.signature(func)
        except Exception:
            return False
        return kwarg in signature.parameters

    def _firegate_sync_config(self):
        try:
            fg = wiz.model("portal/trading/struct/firegate_bridge")
            cfg = fg.load_bridge_config(self)
        except Exception:
            cfg = {}
        enabled = bool(cfg.get("enabled")) and bool(cfg.get("auto_sync_enabled", True)) and bool(cfg.get("email"))
        try:
            interval_sec = int(float(cfg.get("auto_sync_interval_sec", 600) or 600))
        except Exception:
            interval_sec = 600
        return {
            "enabled": enabled,
            "interval_sec": max(30, interval_sec),
            "configured": bool(cfg.get("email") and (cfg.get("id_token") or cfg.get("refresh_token"))),
        }

    def run_due_firegate_sync(self, symbol_filter=""):
        cfg = self._firegate_sync_config()
        if cfg.get("enabled") is False:
            return {"enabled": False, "executed": False, "message": "FireGate 자동 동기화 비활성"}
        fg = wiz.model("portal/trading/struct/firegate_bridge")
        sync_fn = getattr(fg, "sync_firegate_authoritative", None) or fg.sync_portfolios_to_local
        result = sync_fn(self, symbol_filter=symbol_filter)
        # FireGate pull can rewrite the same local rows on every poll. The
        # broker verification signature below is the authoritative reset signal.
        return {
            **(result or {}),
            "enabled": True,
            "executed": bool((result or {}).get("executed", False)),
            "interval_sec": cfg.get("interval_sec", 600),
        }

    def _run_loc_reservation_pre_sync(self, symbol_filter=""):
        authoritative = str(self.get_config("firegate_authoritative_reservations_only", "false") or "false").lower() in ("1", "true", "yes", "y", "on")
        if authoritative:
            external_result = {
                "enabled": True,
                "executed": False,
                "skipped": True,
                "message": "예약 검증은 FireGate 원본 기준으로 수행하므로 KIS 체결 동기화는 별도 루틴에서 처리합니다.",
            }
        else:
            external_result = self.run_due_external_cycle_sync(force=False)
        if symbol_filter and self._callable_accepts_kwarg(getattr(self, "run_due_firegate_sync", None), "symbol_filter"):
            firegate_result = self.run_due_firegate_sync(symbol_filter=symbol_filter)
        else:
            firegate_result = self.run_due_firegate_sync()
        return external_result, firegate_result

    def _account_worker_target(self, callback, owner=None):
        """Carry PAPER ownership into child threads; never use global credentials."""
        if not PAPER_MODE:
            return callback
        owner = str(owner or self._current_user_id() or "").strip()
        def run(*args, **kwargs):
            import flask
            if not owner:
                raise RuntimeError('PAPER worker requires an authenticated owner')
            with wiz.server.app.flask.test_request_context('/'):
                flask.session['id'] = owner
                if not self.orm.use('user').get(id=owner):
                    raise RuntimeError('PAPER worker owner no longer exists')
                return callback(*args, **kwargs)
        return run

    def _ensure_background_worker(self, owner=None):
        if _os.environ.get("STOCK8_BUILD_ONLY") == "1" or "build" in _sys.argv:
            return
        if not PAPER_MODE:
            # A dispatcher that cannot start (e.g. no memory for a thread)
            # must not fail every Struct() and with it the page that turns
            # switches OFF; the watchdog retries with backoff and alerts.
            try:
                self._ensure_live_policy_workers()
            except Exception as exc:
                print(f"Stock8 live policy worker start failed: {type(exc).__name__}")
            try:
                self._ensure_worker_watchdog()
            except Exception as exc:
                print(f"Stock8 worker watchdog start failed: {type(exc).__name__}")
            try:
                self._ensure_live_coin_worker()
            except Exception as exc:
                print(f"Stock8 coin worker start failed: {type(exc).__name__}")
            try:
                self._ensure_live_keep_awake_worker()
            except Exception as exc:
                print(f"Stock8 keep-awake worker start failed: {type(exc).__name__}")
            return
        owner = str(owner or self._current_user_id() or "").strip()
        if not owner:
            return
        # Only a process that runs a PAPER worker watches it (scripts loading
        # Struct without a session never get here).
        try:
            self._ensure_worker_watchdog()
        except Exception as exc:
            print(f"Stock8 worker watchdog start failed: {type(exc).__name__}")
        try:
            self._ensure_paper_trend_hold_worker()
        except Exception as exc:
            print(f"Stock8 US trend hold worker start failed: {type(exc).__name__}")
        started = False
        state = self._worker_state(owner)
        with _STRUCT_WORKER_LOCK:
            worker = state.get("thread")
            cached_engine_id = int(state.get("engine_id", 0) or 0)
            cached_daytrade_id = int(state.get("daytrade_model_id", 0) or 0)
            # HTTP requests may construct a fresh Struct/model wrapper while
            # the process-wide worker is healthy. Comparing object identities
            # here used to bump the generation on every dashboard refresh,
            # causing the active worker to exit before its first trading cycle.
            if worker is not None and worker.is_alive():
                Struct._worker_started = True
                Struct._worker_thread = worker
                Struct._worker_engine_id = cached_engine_id
                Struct._worker_daytrade_id = cached_daytrade_id
                return
            current_engine_id = id(self._daytrade_engine_model())
            current_daytrade_id = id(self._daytrade_model())
            generation = int(state.get("generation", 0) or 0) + 1
            state["generation"] = generation
            state["engine_id"] = current_engine_id
            state["daytrade_model_id"] = current_daytrade_id
            state["force_run"] = True
            thread = threading.Thread(target=self._account_worker_target(self._background_worker_loop, owner), args=(generation,), daemon=True, name="trading-daytrade-worker")
            thread.start()
            started = True
            state["thread"] = thread
            Struct._worker_thread = thread
            Struct._worker_started = True
            Struct._worker_engine_id = current_engine_id
            Struct._worker_daytrade_id = current_daytrade_id
            Struct._worker_force_run = True
        if started:
            self._remember_paper_worker_owner(owner)

    def resume_paper_worker(self):
        """Resume the PAPER worker after a server restart, before anyone logs in.

        Only the server bootstrap calls this. Scripts that load Struct without
        a session never start a second worker against the same account.
        """
        if not PAPER_MODE or self._current_user_id():
            return ""
        owner = self._remembered_paper_worker_owner()
        if owner:
            self._ensure_background_worker(owner=owner)
        return owner

    def _remembered_paper_worker_owner(self):
        # The owner must still exist and keep PAPER access; otherwise wait for a login.
        try:
            owner = str(self._lookup_config_value(_PAPER_WORKER_OWNER_KEY, "") or "").strip()
            if not owner or not self.orm.use("user").get(id=owner):
                return ""
            if not wiz.model("portal/trading/paper_subscription")(wiz.server.path.root).enabled(owner):
                return ""
            return owner
        except Exception:
            return ""

    def _remember_paper_worker_owner(self, owner):
        # Another PAPER user who happens to start the worker first must not
        # replace a remembered owner who still exists, unless they are an admin.
        try:
            remembered = str(self._lookup_config_value(_PAPER_WORKER_OWNER_KEY, "") or "").strip()
            if remembered == owner:
                return
            if remembered and self.orm.use("user").get(id=remembered) and not self._current_user_is_admin(owner):
                return
            self._write_config_value(_PAPER_WORKER_OWNER_KEY, owner, "PAPER worker owner resumed after a restart")
        except Exception:
            pass

    @property
    def live_data_scope(self):
        import hashlib
        account = str(getattr(self.broker_api, 'account_no', '') or '')
        return hashlib.sha256((self.broker_provider + ':' + account).encode()).hexdigest()[:24]

    def _ensure_live_policy_workers(self):
        """LIVE never runs against the legacy global/admin credential fallback.

        Resume only explicitly approved account policies under their owner's
        session. Entry research, exits and LOC have separate workers so a slow
        recommendation must not block exit checks.
        """
        registry_key = _LIVE_POLICY_WORKERS_KEY
        with _STRUCT_WORKER_LOCK:
            registry = getattr(_sys, registry_key, None)
            if registry is not None:
                # 12-07: a dispatcher whose thread has ended is started again
                # (worker watchdog). A live or still-starting one is kept;
                # account jobs keep their registry so live jobs are never doubled.
                previous = registry.get('thread')
                if not _worker_watchdog_enabled() or previous is None or previous.is_alive():
                    return False
                registry['thread'] = None
            else:
                registry = {'jobs': {}, 'error': ''}
                setattr(_sys, registry_key, registry)
            registry['dispatch_starts'] = int(registry.get('dispatch_starts', 0) or 0) + 1

        def account_job(policy_key, owner, job):
            import flask
            state = registry['jobs'][(policy_key, job)]
            with wiz.server.app.flask.test_request_context('/'):
                flask.session['id'] = owner
                trading = None
                while True:
                    # Progress stamp for the worker watchdog (also while OFF).
                    state['heartbeat_ts'] = time.time()
                    try:
                        if trading is None:
                            trading = Struct()
                        # Resolve account every time: edited credentials must
                        # not silently inherit a previous account's permission.
                        if trading.order_policy._key() != policy_key:
                            state['status'] = 'account_changed'
                            return
                        if job == 'verify':
                            # Read-only: checks orders already sent, so it also
                            # finishes them after a switch is turned OFF.
                            state['status'] = 'checking'
                            result = trading.run_trade_verification()
                            state['message'] = f"검증 {int(result.get('checked', 0) or 0)}건"
                            state['status'] = 'waiting'
                            state['last_check'] = _kst_now().isoformat()
                            state['error'] = ''
                            time.sleep(30)
                            continue
                        policy = trading.order_policy.read()
                        lane = 'infinite_buy' if job in ('loc', 'sync') else ('daytrade_us' if job.endswith('_us') else 'daytrade_ks')
                        state['status'] = 'off'
                        if policy.get(lane) is True and (lane == 'infinite_buy' or trading.order_policy.daytrade_allowed()):
                            state['status'] = 'checking'
                            if job == 'sync':
                                # Read broker fills independently of reservation blocks.
                                # Bounded lookback avoids replaying months on each poll.
                                result = trading.engine.sync_external_cycle_trades(lookback_days=2, recent_only=True)
                                trading.engine.sync_firegate_strategy_metadata()
                                state['message'] = str(result.get('message', '') or '')
                                state['result_status'] = result.get('status', '')
                            elif job == 'loc':
                                result = trading.run_due_loc_automation()
                                if isinstance(result, dict):
                                    state['message'] = str(result.get('message', '') or '')
                                    state['schedule_window'] = result.get('schedule_window', '')
                                    state['result_status'] = result.get('status', '')
                                try:
                                    state['reverse_moc'] = trading.run_firegate_reverse_moc()
                                except Exception as exc:
                                    state['reverse_moc'] = {'status': 'error', 'message': str(exc)[:200]}
                            else:
                                for market in (('US',) if job.endswith('_us') else ('KS',)):
                                    seed_key = 'daytrade_us_default_seed' if market == 'US' else 'daytrade_default_seed'
                                    seed = float(trading.get_config(seed_key, '5000000') or '5000000')
                                    if job.startswith('exit'):
                                        trading.daytrade_engine.execute_exit_watch(requested_seed=seed, market=market)
                                    else:
                                        trading.daytrade_engine.auto_cycle(requested_seed=seed, market=market)
                            state['status'] = 'waiting'
                        state['last_check'] = _kst_now().isoformat()
                        state['error'] = ''
                    except Exception as exc:
                        try:
                            state['status'] = 'error'
                            state['error'] = str(exc)[:200]
                        except Exception:
                            pass  # a failing handler must not end the job
                    time.sleep(300 if job == 'sync' else (15 if job.startswith('exit') else 30))

        def dispatch():
            while True:
                registry['heartbeat_ts'] = time.time()
                try:
                    # This ORM accepts field predicates, not Django-style
                    # key__startswith. Unknown fields are silently ignored.
                    rows = self.orm.use('trading_config', module='trading').rows(
                        key=lambda field: field.startswith('order_policy_v1:'), dump=10000) or []
                    for row in rows:
                        if not str(row.get('key', '')).startswith('order_policy_v1:'):
                            continue
                        try:
                            policy = _json.loads(row.get('value', '{}'))
                            if not isinstance(policy, dict):
                                continue
                        except (ValueError, TypeError):
                            # A corrupt account must not starve healthy accounts.
                            continue
                        owner = str(policy.get('owner_user_id', '') or '')
                        if not owner or not any(policy.get(k) is True for k in ('infinite_buy', 'daytrade_ks', 'daytrade_us')):
                            continue
                        if not self.orm.use('user').get(id=owner):
                            continue
                        for job in ('loc', 'sync', 'verify', 'exit_ks', 'entry_ks', 'exit_us', 'entry_us'):
                            if job not in ('loc', 'sync', 'verify') and not self._current_user_is_admin(owner):
                                continue
                            key = (row['key'], job)
                            existing = registry['jobs'].get(key, {})
                            if existing.get('thread') and existing['thread'].is_alive():
                                continue
                            state = {'status': 'starting', 'error': ''}
                            thread = threading.Thread(target=account_job, args=(row['key'], owner, job), daemon=True, name='stock8-live-' + job)
                            state['thread'] = thread
                            registry['jobs'][key] = state
                            thread.start()
                    registry['error'] = ''
                except Exception as exc:
                    try:
                        registry['error'] = str(exc)[:200]
                    except Exception:
                        pass
                # LIVE has no PAPER maintenance loop; trim the order log here.
                try:
                    self._maybe_trim_trade_logs()
                except Exception:
                    pass
                time.sleep(5)
        thread = threading.Thread(target=dispatch, daemon=True, name='stock8-live-policy-dispatch')
        try:
            thread.start()
        finally:
            # Published only once started: a caller that sees the claimed None
            # meanwhile waits. A failed start leaves an ended thread to retry.
            registry['thread'] = thread
        return True

    # ------------------------------------------------------------------ coin
    def coin_policy_read(self):
        """The coin policy row, read straight from the DB (never the cache)."""
        engine_cls = self.model("coin_engine")
        row = self.orm.use("trading_config", module="trading").get(key=_COIN_POLICY_KEY)
        try:
            raw = _json.loads((row or {}).get("value", "") or "{}")
        except (ValueError, TypeError):
            raw = {}
        return engine_cls.normalize_policy(raw)

    def coin_policy_write(self, updates):
        """Merge updates into the policy row; stamps the session owner."""
        uid = str(self._current_user_id() or "")
        if not uid or not self._current_user_is_admin(uid):
            raise PermissionError("코인 설정은 관리자만 바꿀 수 있습니다.")
        if PAPER_MODE:
            raise PermissionError("코인 자동매매는 실투자 서버(3001)에서만 관리합니다.")
        engine_cls = self.model("coin_engine")
        with _COIN_POLICY_LOCK:
            policy = self.coin_policy_read()
            policy.update(updates or {})
            policy["owner_user_id"] = uid
            policy["updated_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
            policy = engine_cls.normalize_policy(policy)
            self._write_config_value(_COIN_POLICY_KEY, _json.dumps(policy, ensure_ascii=False), "Coin automation policy (admin)", False)
        registry = _sys.__dict__.get(_COIN_WORKER_KEY) or {}
        wake = registry.get("wake")
        if wake is not None:
            wake.set()
        return policy

    def coin_keys(self, owner):
        owner = str(owner or "").strip()
        if not owner:
            return "", ""
        access = self._lookup_config_value(self._user_config_key(owner, "upbit_access_key"), "")
        secret = self._lookup_config_value(self._user_config_key(owner, "upbit_secret_key"), "")
        return str(access or ""), str(secret or "")

    def coin_save_keys(self, owner, access_key, secret_key):
        for name, value in (("upbit_access_key", access_key), ("upbit_secret_key", secret_key)):
            self._write_config_value(self._user_config_key(owner, name), str(value or ""), f"Upbit {name} (encrypted)", True)

    def coin_data_dirs(self, owner):
        root = wiz.project.fs().abspath("data/live/coin")
        engine_cls = self.model("coin_engine")
        return _os.path.join(root, engine_cls.owner_scope(owner)), _os.path.join(root, "candles"), root

    def _coin_order_guard(self, method, path, params, info):
        """Re-checked before every Upbit POST/DELETE (UpbitApi fails closed without it)."""
        if PAPER_MODE or COIN_HARD_LOCKED:
            raise PermissionError("이 서버에서는 코인 주문이 잠겨 있습니다.")
        policy = self.coin_policy_read()
        owner = str(self._current_user_id() or "")
        if policy["mode"] != "live":
            raise PermissionError("코인 실거래 모드가 아닙니다.")
        if not owner or owner != policy["owner_user_id"] or not self._current_user_is_admin(owner):
            raise PermissionError("코인 실거래 소유자(관리자) 확인 실패")
        access, _secret = self.coin_keys(owner)
        engine_cls = self.model("coin_engine")
        if not policy["account_fp"] or engine_cls.account_fingerprint(access) != policy["account_fp"]:
            raise PermissionError("업비트 키가 실거래 승인 때와 다릅니다. 다시 승인해주세요.")
        market = str((info or {}).get("market") or (params or {}).get("market") or "")
        if market and market not in engine_cls.ALL_MARKETS:
            raise PermissionError(f"허용되지 않은 마켓: {market}")
        if (info or {}).get("side") == "bid":
            if market not in policy["markets"]:
                raise PermissionError(f"운용 대상이 아닌 마켓 매수: {market}")
            if float((info or {}).get("krw") or 0) > float(policy["max_order_krw"]) + 1:
                raise PermissionError(f"1회 주문 한도 ₩{policy['max_order_krw']:,} 초과")

    def _coin_log(self, event, market, action, message, payload, price=0.0, order_no=""):
        self.db("trade_log").insert({
            "cycle_id": f"coin:{market or 'all'}",
            "symbol": market or "COIN",
            "event_type": event,
            "action": action,
            "order_no": str(order_no or ""),
            "order_price": float(price or 0),
            "order_qty": 0,
            "filled_price": float(price or 0) if action in ("BUY", "SELL") else 0,
            "filled_qty": 0,
            "message": str(message or "")[:2000],
            "raw_response": _json.dumps({"market": "COIN", "exchange": "UPBIT", "currency": "KRW", **(payload or {})}, ensure_ascii=False, default=str),
        })
        try:
            self._coin_alert(event, message)
        except Exception:
            pass  # an alert must never break the ledger

    # ---------------------------------------------------------- coin alerts
    def coin_alert_settings(self, owner):
        owner = str(owner or "").strip()
        if not owner:
            return {"webhook": "", "hc_url": "", "notify_shadow": True}
        webhook = self._lookup_config_value(self._user_config_key(owner, "coin_discord_webhook"), "")
        hc_url = self._lookup_config_value(self._user_config_key(owner, "coin_hc_ping_url"), "")
        shadow = self._lookup_config_value(self._user_config_key(owner, "coin_notify_shadow"), "true")
        return {"webhook": str(webhook or ""), "hc_url": str(hc_url or ""),
                "notify_shadow": str(shadow or "true").lower() != "false"}

    def coin_save_alert_settings(self, owner, webhook=None, hc_url=None, notify_shadow=None):
        """None leaves a field unchanged; "" clears it. URLs are secrets (encrypted)."""
        if webhook is not None:
            self._write_config_value(self._user_config_key(owner, "coin_discord_webhook"), str(webhook), "Coin alerts Discord webhook (encrypted)", True)
        if hc_url is not None:
            self._write_config_value(self._user_config_key(owner, "coin_hc_ping_url"), str(hc_url), "Coin heartbeat healthchecks.io URL (encrypted)", True)
        if notify_shadow is not None:
            self._write_config_value(self._user_config_key(owner, "coin_notify_shadow"), "true" if notify_shadow else "false", "Coin alerts for shadow trades", False)

    def _coin_notify(self, owner, text):
        settings = self.coin_alert_settings(owner)
        if settings["webhook"]:
            self.model("notifier").shared().discord(settings["webhook"], f"[stock8 코인] {text}")

    def _coin_alert(self, event, message):
        label = _COIN_ALERT_EVENTS.get(event)
        if not label:
            return
        owner = self.coin_policy_read()["owner_user_id"]
        settings = self.coin_alert_settings(owner)
        if not settings["webhook"] or (event.startswith("COIN_SHADOW_") and not settings["notify_shadow"]):
            return
        if "[점검]" in str(message or ""):
            return  # fidelity-probe trades are not the user's strategy
        text = str(message or "").replace("[모의] ", "")
        self.model("notifier").shared().discord(settings["webhook"], f"[stock8 코인] {label} · {text}")

    def _coin_watchdog(self, registry, watch, policy, engine):
        """Runs after every coin worker pass: heartbeat ping, a start/mode
        notice, repeated-error and missed-decision alerts (once each)."""
        owner = policy["owner_user_id"]
        if not owner:
            return
        now = time.time()
        mode_label = {"off": "꺼짐", "shadow": "모의 운용", "live": "실거래"}.get(policy["mode"], policy["mode"])
        if watch.get("mode") != policy["mode"]:
            if watch.get("mode") is None:
                if policy["mode"] != "off":
                    self._coin_notify(owner, f"▶️ 코인 작업 시작 · {mode_label} (서버 시작 또는 PC 재시작 후)")
            else:
                self._coin_notify(owner, f"🔁 코인 모드 변경 · {mode_label}")
            watch["mode"] = policy["mode"]
        if registry.get("status") == "error":
            watch["errors"] = int(watch.get("errors") or 0) + 1
            if watch["errors"] == _COIN_ERROR_ALERT_AFTER:
                self._coin_notify(owner, f"❗ 코인 작업 오류가 반복됩니다: {registry.get('error', '')}")
        else:
            if int(watch.get("errors") or 0) >= _COIN_ERROR_ALERT_AFTER:
                self._coin_notify(owner, "✅ 코인 작업이 다시 정상입니다")
            watch["errors"] = 0
        if engine is not None and policy["mode"] != "off":
            bar_end = int(now) // (4 * 3600) * (4 * 3600)
            last = int((engine.state or {}).get("last_decision_bar_end") or 0)
            if now > bar_end + 900 and last < bar_end and watch.get("overdue") != bar_end:
                watch["overdue"] = bar_end
                self._coin_notify(owner, "⚠️ 4시간봉 판단이 15분 넘게 늦어지고 있습니다 (시세 조회 실패 등)")
        if now - float(watch.get("ping_at") or 0) >= _COIN_HEARTBEAT_SEC:
            watch["ping_at"] = now
            hc_url = self.coin_alert_settings(owner)["hc_url"]
            if hc_url:
                self.model("notifier").shared().ping(hc_url, fail=int(watch.get("errors") or 0) >= _COIN_ERROR_ALERT_AFTER)

    def coin_build_engine(self, policy, owner, probe=False):
        engine_cls = self.model("coin_engine")
        api_cls = self.model("upbit_api")
        strategy = self.model("coin_strategy")
        access, secret = self.coin_keys(owner)
        if policy["mode"] == "live" and not (access and secret):
            raise RuntimeError("업비트 API 키가 없어 실거래를 시작할 수 없습니다.")
        guard = self._coin_order_guard if policy["mode"] == "live" else None
        api = api_cls(access, secret, order_guard=guard)
        state_dir, candle_dir, _root = self.coin_data_dirs(owner)
        if probe:
            api = api_cls(access, secret)  # shadow only: no order guard, this client never orders
        return engine_cls(api, state_dir, candle_dir, policy, strategy, log=self._coin_log, error_cls=api_cls.Error,
                          stream=self.model("upbit_ws").shared(), probe=probe)

    def coin_shadow_progress(self, owner, max_age_sec=600):
        """Shadow-run progress (coin_shadow_check), cached for max_age_sec.
        The ledger (shadow_check.json) keeps compared signals after the 80-day
        candle window has rolled past them."""
        cache = _sys.__dict__.setdefault("_stock8_coin_shadow_progress", {})
        hit = cache.get(owner)
        if hit and time.time() - hit[0] < max_age_sec:
            return hit[1]
        state_dir, candle_dir, _root = self.coin_data_dirs(owner)
        try:
            with open(_os.path.join(state_dir, "state_shadow.json"), encoding="utf-8") as handle:
                state = _json.load(handle)
        except (OSError, ValueError):
            return None
        engine_cls = self.model("coin_engine")
        checker = self.model("coin_shadow_check")
        candles = {}
        for market in engine_cls.ALL_MARKETS:
            try:
                with open(_os.path.join(candle_dir, f"{market}_60m.json"), encoding="utf-8") as handle:
                    candles[market] = _json.load(handle)
            except (OSError, ValueError):
                pass
        try:
            with open(_os.path.join(state_dir, "state_probe.json"), encoding="utf-8") as handle:
                probe_state = _json.load(handle)
        except (OSError, ValueError):
            probe_state = {}
        for market in (probe_state.get("sleeves") or {}):
            try:
                with open(_os.path.join(candle_dir, f"{market}_60m.json"), encoding="utf-8") as handle:
                    candles[market] = _json.load(handle)
            except (OSError, ValueError):
                pass
        held = set(state.get("sleeves") or {}) | set(probe_state.get("sleeves") or {})
        candles = {m: c for m, c in candles.items() if m in held}
        events = []
        sides = {"COIN_SHADOW_BUY": "BUY", "COIN_SHADOW_SELL": "SELL", "COIN_SKIP_BELOW_STOP": "SKIP"}
        rows = []
        for prefix in ("COIN_SHADOW_", "COIN_SKIP_"):
            rows += self.db("trade_log").rows(event_type__startswith=prefix, orderby="created", order="ASC", dump=5000) or []
        for row in rows:
            side = sides.get(row.get("event_type"))
            if not side:
                continue
            try:
                payload = _json.loads(row.get("raw_response") or "{}")
            except (ValueError, TypeError):
                payload = {}
            if side == "SKIP" and not payload.get("shadow"):
                continue  # a live-mode skip is not part of the shadow run
            events.append({"time": checker.kst_epoch(row.get("created", "")), "market": row.get("symbol", ""),
                           "side": side, "bar_end": payload.get("bar_end"), "price": payload.get("price"),
                           "probe": bool(payload.get("probe"))})
        ledger_path = _os.path.join(state_dir, "shadow_check.json")
        try:
            with open(ledger_path, encoding="utf-8") as handle:
                ledger = _json.load(handle)
        except (OSError, ValueError):
            ledger = {}
        summary, ledger = checker.check(self.model("coin_strategy"), state, events, candles, ledger, time.time())
        summary["entries_main"] = sum(1 for ev in events if ev["side"] == "BUY" and not ev["probe"] and ev["time"] >= summary["started_at"])
        summary["entries_probe"] = summary["entries"] - summary["entries_main"]
        summary["probe_markets"] = sorted(probe_state.get("sleeves") or {})
        tmp = ledger_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            _json.dump(ledger, handle)
        _os.replace(tmp, ledger_path)
        cache[owner] = (time.time(), summary)
        return summary

    def coin_worker_status(self):
        registry = _sys.__dict__.get(_COIN_WORKER_KEY) or {}
        thread = registry.get("thread")
        return {
            "process": "LIVE" if not PAPER_MODE else "PAPER",
            "hard_locked": COIN_HARD_LOCKED,
            "alive": bool(thread and thread.is_alive()),
            **{k: v for k, v in registry.items() if k not in ("thread", "wake", "lock_handle")},
            "keep_awake": self._keep_awake_status(),
        }

    def _keep_awake_status(self):
        thread = _sys.__dict__.get("_stock8_keep_awake_thread")
        state = dict(_sys.__dict__.get("_stock8_keep_awake") or {})
        state["alive"] = bool(thread is not None and getattr(thread, "is_alive", lambda: False)())
        return state

    def _coin_process_lock(self):
        """Non-blocking OS file lock held for the worker's lifetime: a second
        LIVE process on the same data never trades (released on exit)."""
        _state_dir, _candles, root = self.coin_data_dirs("lock")
        _os.makedirs(root, exist_ok=True)
        handle = open(_os.path.join(root, "worker.lock"), "a+")
        try:
            if _os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            handle.close()
            return None

    def _ensure_live_keep_awake_worker(self):
        """10-31: keep the PC from idle sleep while trading needs it (see
        keep_awake.py). One thread owns the Windows request for the process."""
        if PAPER_MODE or _os.name != "nt":
            return
        with _COIN_WORKER_LOCK:
            if _sys.__dict__.get("_stock8_keep_awake_thread") is not None:
                return
            _sys.__dict__["_stock8_keep_awake_thread"] = True
        mod = self.model("keep_awake")
        coin_root = wiz.project.fs().abspath("data/live/coin")
        state = mod.STATE

        def run():
            while True:
                try:
                    coin_on = False
                    try:
                        with wiz.server.app.flask.test_request_context("/"):
                            coin_on = self.coin_policy_read().get("mode") in ("shadow", "live")
                    except Exception:
                        pass
                    now = _dt.datetime.now(_dt.timezone.utc)
                    awake, reason = mod.needed(now, coin_on=coin_on, coin_held=mod.coin_held(coin_root))
                    if awake != state["awake"] or reason != state["reason"]:
                        mod.apply(awake)
                        state.update(awake=awake, reason=reason, since=_kst_now().strftime("%Y-%m-%d %H:%M:%S"))
                        print(f"Stock8 keep-awake: {'ON ' + reason if awake else 'OFF'}")
                    state["error"] = ""
                except Exception as exc:
                    state["error"] = str(exc)[:200]
                time.sleep(60)

        thread = threading.Thread(target=run, daemon=True, name="stock8-live-keep-awake")
        _sys.__dict__["_stock8_keep_awake_thread"] = thread
        thread.start()

    def _ensure_live_coin_worker(self):
        if PAPER_MODE or COIN_HARD_LOCKED:
            return
        with _COIN_WORKER_LOCK:
            if _sys.__dict__.get(_COIN_WORKER_KEY) is not None:
                return
            registry = {"status": "starting", "error": "", "last_check": "", "wake": threading.Event()}
            _sys.__dict__[_COIN_WORKER_KEY] = registry

        def coin_job():
            import flask
            # Every pass runs inside a request context (wiz.model / fs / ORM
            # need one); the session owner is set only when the policy is ON.
            with wiz.server.app.flask.test_request_context("/"):
                registry["lock_handle"] = self._coin_process_lock()
            if registry["lock_handle"] is None:
                registry["status"] = "locked_elsewhere"
                return
            engine, engine_sig, trading = None, None, None
            probe_engine, probe_owner = None, None
            watch = {}
            while True:
                delay = 15.0
                policy = None
                try:
                    with wiz.server.app.flask.test_request_context("/"):
                        policy = self.coin_policy_read()
                        owner = policy["owner_user_id"]
                        if policy["mode"] == "off" or not owner or not self.orm.use("user").get(id=owner) \
                                or not self._current_user_is_admin(owner):
                            registry["status"] = "off"  # strict no-op: no Upbit call at all
                            engine, engine_sig = None, None
                            probe_engine = None
                            stream = _sys.__dict__.get("_stock8_upbit_trade_stream")
                            if stream is not None:
                                stream.clear()  # close a stop-watch connection left from ON
                        else:
                            flask.session["id"] = owner
                            if trading is None:
                                trading = Struct()
                            sig = (owner, policy["mode"], policy["account_fp"])
                            if engine is None or engine_sig != sig:
                                engine = trading.coin_build_engine(policy, owner)
                                engine_sig = sig
                            else:
                                engine.update_policy(policy)
                            result = engine.step()
                            delay = float(result.get("next_delay", 10) or 10)
                            registry["status"] = policy["mode"]
                            if policy.get("probe", True):
                                try:
                                    if probe_engine is None or probe_owner != owner:
                                        probe_engine = trading.coin_build_engine(policy, owner, probe=True)
                                        probe_owner = owner
                                    else:
                                        probe_engine.update_policy(policy)
                                    delay = min(delay, float(probe_engine.step().get("next_delay", 10) or 10))
                                    registry["probe_error"] = ""
                                except Exception as exc:  # the probe never stops the 4-coin ledger
                                    registry["probe_error"] = str(exc)[:200]
                                    probe_engine = None
                            else:
                                probe_engine = None
                    registry["last_check"] = _kst_now().isoformat()
                    registry["error"] = ""
                except Exception as exc:
                    registry["status"] = "error"
                    registry["error"] = str(exc)[:200]
                    engine, engine_sig = None, None
                    delay = 30.0
                try:
                    with wiz.server.app.flask.test_request_context("/"):
                        self._coin_watchdog(registry, watch, policy or self.coin_policy_read(), engine)
                except Exception:
                    pass  # alerts never stop the worker
                registry["wake"].wait(delay)
                registry["wake"].clear()

        thread = threading.Thread(target=coin_job, daemon=True, name="stock8-live-coin")
        registry["thread"] = thread
        thread.start()

    # ------------------------------------------------------- US trend hold
    def us_trend_hold_policy_read(self):
        """The PAPER US trend-hold policy row, read straight from the DB."""
        engine_cls = self.model("us_trend_hold")
        row = self.orm.use("trading_config", module="trading").get(key=_USTH_POLICY_KEY)
        try:
            raw = _json.loads((row or {}).get("value", "") or "{}")
        except (ValueError, TypeError):
            raw = {}
        return engine_cls.normalize_policy(raw)

    def us_trend_hold_policy_write(self, updates):
        uid = str(self._current_user_id() or "")
        if not uid or not self._current_user_is_admin(uid):
            raise PermissionError("미장 추세 보유 설정은 관리자만 바꿀 수 있습니다.")
        if not PAPER_MODE:
            raise PermissionError("미장 추세 보유는 모의투자 서버(3002)에서만 운용합니다.")
        engine_cls = self.model("us_trend_hold")
        policy = self.us_trend_hold_policy_read()
        policy.update(updates or {})
        policy["owner_user_id"] = uid
        policy["updated_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
        policy = engine_cls.normalize_policy(policy)
        self._write_config_value(_USTH_POLICY_KEY, _json.dumps(policy, ensure_ascii=False), "US daily trend hold policy (PAPER)", False)
        registry = _sys.__dict__.get(_USTH_WORKER_KEY) or {}
        if registry.get("wake") is not None:
            registry["wake"].set()
        self._ensure_paper_trend_hold_worker()
        return policy

    def us_trend_hold_dir(self):
        return wiz.project.fs().abspath("data/paper/us_trend_hold")

    def us_trend_hold_ledger(self):
        try:
            with open(_os.path.join(self.us_trend_hold_dir(), "state.json"), encoding="utf-8") as handle:
                return _json.load(handle)
        except (OSError, ValueError):
            return {}

    def us_trend_hold_reserved_symbols(self):
        """ETFs the trend-hold sleeve owns or may buy: the day-trade lane must
        neither adopt nor trade them (it reconciles every US holding)."""
        if not PAPER_MODE:
            return set()
        engine_cls = self.model("us_trend_hold")
        reserved = set()
        if self.us_trend_hold_policy_read()["enabled"]:
            reserved |= {etf for _index, etf in engine_cls.PAIRS}
        for etf, sleeve in ((self.us_trend_hold_ledger() or {}).get("sleeves") or {}).items():
            if int((sleeve or {}).get("qty") or 0) > 0 or (sleeve or {}).get("pending"):
                reserved.add(str(etf).upper())
        return reserved

    def _us_trend_hold_closes(self, symbol):
        """Adjusted daily closes (the backtest used the same source); KIS
        daily prices stop at ~100 bars, short of the 126-session lookback."""
        import yfinance as yf
        hist = yf.Ticker(symbol).history(period="1y", interval="1d", auto_adjust=True)
        if hist is None or hist.empty:
            return []
        return [(ts.strftime("%Y-%m-%d"), float(close)) for ts, close in hist["Close"].dropna().items()]

    def _us_trend_hold_log(self, event, symbol, action, message, payload, price=0.0, order_no=""):
        filled = event == "USTH_FILL"
        qty = int((payload or {}).get("qty") or 0)
        self.db("trade_log").insert({
            "cycle_id": f"us_trend_hold:{symbol or 'all'}",
            "symbol": symbol or "USTH",
            "event_type": event,
            "action": action,
            "order_no": str(order_no or ""),
            "order_price": float(price or 0),
            "order_qty": qty,
            "filled_price": float(price or 0) if filled else 0,
            "filled_qty": qty if filled else 0,
            "message": str(message or "")[:2000],
            "raw_response": _json.dumps({"market": "US", "exchange": "AMEX", "currency": "USD", **(payload or {})}, ensure_ascii=False, default=str),
        })

    def us_trend_hold_build_engine(self, policy):
        engine_cls = self.model("us_trend_hold")
        kis = self.kis_api
        holidays = getattr(kis, "US_MARKET_HOLIDAYS", {}) or {}
        early_closes = getattr(kis, "US_EARLY_CLOSES", {}) or {}
        return engine_cls(kis, self.us_trend_hold_dir(), policy, self._us_trend_hold_closes,
                          log=self._us_trend_hold_log, holiday_fn=lambda day: holidays.get(day, ""),
                          early_close_fn=lambda day: early_closes.get(day, ""))

    def us_trend_hold_worker_status(self):
        registry = _sys.__dict__.get(_USTH_WORKER_KEY) or {}
        thread = registry.get("thread")
        return {"process": "PAPER" if PAPER_MODE else "LIVE", "alive": bool(thread and thread.is_alive()),
                **{k: v for k, v in registry.items() if k not in ("thread", "wake")}}

    def _ensure_paper_trend_hold_worker(self):
        if not PAPER_MODE:
            return
        with _USTH_WORKER_LOCK:
            if _sys.__dict__.get(_USTH_WORKER_KEY) is not None:
                return
            registry = {"status": "starting", "error": "", "last_check": "", "wake": threading.Event()}
            _sys.__dict__[_USTH_WORKER_KEY] = registry

        def job():
            import flask
            engine, engine_owner, trading = None, None, None
            while True:
                delay = 300.0
                try:
                    with wiz.server.app.flask.test_request_context("/"):
                        policy = self.us_trend_hold_policy_read()
                        owner = policy["owner_user_id"]
                        ledger = self.us_trend_hold_ledger()
                        pending = any((s or {}).get("pending") for s in (ledger.get("sleeves") or {}).values())
                        if not owner or not self.orm.use("user").get(id=owner) or not self._current_user_is_admin(owner) \
                                or (not policy["enabled"] and not pending):
                            registry["status"] = "off"  # no KIS call at all
                            engine, engine_owner = None, None
                        else:
                            flask.session["id"] = owner
                            if trading is None:
                                trading = Struct()
                            if engine is None or engine_owner != owner:
                                engine = trading.us_trend_hold_build_engine(policy)
                                engine_owner = owner
                            else:
                                engine.update_policy(policy)
                            delay = float(engine.step().get("next_delay", 60) or 60)
                            registry["status"] = "on" if policy["enabled"] else "settling"
                    registry["last_check"] = _kst_now().isoformat()
                    registry["error"] = ""
                except Exception as exc:
                    registry["status"] = "error"
                    registry["error"] = str(exc)[:200]
                    engine, engine_owner = None, None
                    delay = 120.0
                registry["wake"].wait(delay)
                registry["wake"].clear()

        thread = threading.Thread(target=job, daemon=True, name="stock8-paper-us-trend-hold")
        registry["thread"] = thread
        thread.start()

    def _worker_interval_sec(self):
        try:
            value = int(float(self.get_config("daytrade_auto_interval_sec", "15") or 15))
        except Exception:
            value = 15
        return max(5, value)

    def _write_worker_status_snapshot(self, payload):
        # 11-27: every PAPER owner's worker overwrites this one file, so the
        # snapshot names its owner (the worker runs in that owner's session);
        # the daily report trusts it only for that user. File only: the
        # in-memory last_result keeps its keys.
        try:
            owner = str(self._current_user_id() or "")
        except Exception:
            owner = ""
        try:
            import json as _json
            fs = wiz.project.fs()
            data_root = "data/paper/daytrade" if PAPER_MODE else "data/live/daytrade"
            fs.makedirs(data_root)
            safe_payload = _json.loads(_json.dumps(payload or {}, ensure_ascii=False, default=str))
            if isinstance(safe_payload, dict):
                safe_payload["owner_user_id"] = owner
            fs.write.json(f"{data_root}/worker_status.json", safe_payload)
        except Exception:
            pass

    def _poll_or_start_paper_loc_emulation(self, state):
        """Run the PAPER close-time decision off the trading loop.

        Outside the decision window this only reads the clock, so the
        heartbeat can poll it every tick.
        """
        base = {'enabled': True, 'verified': False, 'blocked': False, 'submitted': False}
        thread = state.get('paper_loc_thread')
        if thread is not None and thread.is_alive():
            return {**base, 'executed': False, 'running': True, 'status': 'running', 'message': '모의 LOC 대체 판정 진행 중'}
        completed = state.pop('paper_loc_result', None)
        if isinstance(completed, dict):
            state['paper_loc_thread'] = None
            state['paper_loc_last'] = completed
            return {**base, **completed}
        window = self.engine.paper_loc_window()
        last = state.get('paper_loc_last') or {}
        done_today = last.get('et_date') == window['et_date'] and last.get('status') == 'completed'
        if window['state'] != 'open' or done_today:
            message = f"모의 LOC 대체: 미국 장 마감 전 {window['window']}에 조건 충족 라인만 지정가 주문"
            if done_today:
                message += f" · 오늘 판정 완료 ({last.get('message', '')})"
            return {**base, 'executed': False, 'status': 'waiting', 'window': window['window'], 'message': message}

        def run_paper_loc():
            try:
                state['paper_loc_result'] = self.engine.run_paper_loc_emulation() or {}
            except Exception as exc:
                state['paper_loc_result'] = {'status': 'error', 'executed': False, 'message': str(exc)[:200]}

        thread = threading.Thread(target=self._account_worker_target(run_paper_loc), daemon=True, name='trading-paper-loc')
        state['paper_loc_thread'] = thread
        thread.start()
        return {**base, 'executed': False, 'running': True, 'status': 'running', 'message': '모의 LOC 대체 판정 시작'}

    def _poll_or_start_loc_automation(self, state, verify=False, reason="worker"):
        """Run slow FireGate/LOC work off the main day-trading loop.

        A single daemon job is allowed at a time. If FireGate is slow, the job
        remains visible as timed out, but KR/US entry and exit checks continue.
        """
        if PAPER_MODE:
            # The broker has no PAPER reservation/LOC service. The engine
            # decides the LOC lines once before the close and sends limits.
            enabled = str(self.get_config('auto_trade_enabled', 'false')).lower() == 'true'
            enabled = enabled and str(self.get_config('loc_auto_schedule_enabled', 'true')).lower() == 'true'
            if not enabled:
                return {'enabled': False, 'executed': False, 'submitted': False, 'blocked': False,
                        'status': 'off', 'verified': False, 'message': '무한매수 매매 OFF'}
            return self._poll_or_start_paper_loc_emulation(state)
        thread = state.get("loc_async_thread")
        if thread is not None and thread.is_alive():
            elapsed = max(0, int(time.time() - float(state.get("loc_async_started_ts", 0.0) or 0.0)))
            try:
                timeout_sec = max(15, int(float(self.get_config("loc_worker_soft_timeout_sec", "45") or 45)))
            except Exception:
                timeout_sec = 45
            return {
                "enabled": True,
                "executed": False,
                "running": True,
                "timed_out": elapsed >= timeout_sec,
                "elapsed_sec": elapsed,
                "reason": reason,
                "message": (
                    f"FireGate/LOC 응답이 {elapsed}초 이상 지연 중입니다. 단타 순환은 독립적으로 계속됩니다."
                    if elapsed >= timeout_sec else
                    "LOC 예약을 FireGate 기준으로 검증/복구하는 중"
                ),
            }

        completed = state.get("loc_async_result")
        if isinstance(completed, dict):
            state["loc_async_result"] = None
            state["loc_async_thread"] = None
            return completed

        def run_loc_job():
            try:
                state["loc_async_result"] = self.run_due_loc_automation(
                    verify=verify,
                    reason=reason,
                ) or {"enabled": True, "executed": False, "message": "LOC 자동화 결과 없음"}
            except Exception as exc:
                state["loc_async_result"] = {
                    "enabled": True,
                    "executed": False,
                    "status": "error",
                    "message": str(exc),
                }

        state["loc_async_started_ts"] = time.time()
        state["loc_async_result"] = None
        thread = threading.Thread(
            target=self._account_worker_target(run_loc_job),
            daemon=True,
            name="trading-loc-worker",
        )
        state["loc_async_thread"] = thread
        thread.start()
        return {
            "enabled": True,
            "executed": False,
            "running": True,
            "timed_out": False,
            "elapsed_sec": 0,
            "reason": reason,
            "message": "LOC 예약을 FireGate 기준으로 검증/복구하는 중",
        }

    def _poll_or_start_external_cycle_sync(self, state, force=False):
        """Run slow broker-history reconciliation outside the trading loop.

        Period P&L and overseas history endpoints can take tens of seconds or
        retry repeatedly in PAPER. Exit monitoring must never wait for them.
        """
        thread = state.get("external_sync_async_thread")
        if thread is not None and thread.is_alive():
            elapsed = max(0, int(time.time() - float(state.get("external_sync_async_started_ts", 0.0) or 0.0)))
            return {
                "enabled": True,
                "executed": False,
                "running": True,
                "elapsed_sec": elapsed,
                "message": "브로커 체결 내역을 백그라운드에서 동기화하는 중",
                "scheduled_window": "08:00-10:00 KST",
            }

        completed = state.get("external_sync_async_result")
        if isinstance(completed, dict):
            state["external_sync_async_result"] = None
            state["external_sync_async_thread"] = None
            return completed

        def run_sync_job():
            try:
                state["external_sync_async_result"] = self.run_due_external_cycle_sync(force=force)
            except Exception as exc:
                state["external_sync_async_result"] = {
                    "enabled": True,
                    "executed": False,
                    "status": "error",
                    "message": str(exc),
                    "scheduled_window": "08:00-10:00 KST",
                }

        state["external_sync_async_started_ts"] = time.time()
        state["external_sync_async_result"] = None
        thread = threading.Thread(
            target=self._account_worker_target(run_sync_job),
            daemon=True,
            name="trading-external-sync-worker",
        )
        state["external_sync_async_thread"] = thread
        thread.start()
        return {
            "enabled": True,
            "executed": False,
            "running": True,
            "elapsed_sec": 0,
            "message": "브로커 체결 내역을 백그라운드에서 동기화하는 중",
            "scheduled_window": "08:00-10:00 KST",
        }

    def _poll_or_start_daytrade_auto(self, state, market="KS"):
        """Keep candidate discovery/training away from the exit heartbeat."""
        market_key = "us" if str(market or "KS").upper() == "US" else "ks"
        thread_key = f"{market_key}_auto_async_thread"
        result_key = f"{market_key}_auto_async_result"
        started_key = f"{market_key}_auto_async_started_ts"
        thread = state.get(thread_key)
        if thread is not None and thread.is_alive():
            elapsed = max(0, int(time.time() - float(state.get(started_key, 0.0) or 0.0)))
            return {
                "executed": False,
                "running": True,
                "elapsed_sec": elapsed,
                "message": f"{'미장' if market_key == 'us' else '국장'} 후보 탐색을 백그라운드에서 실행 중",
            }

        completed = state.get(result_key)
        if isinstance(completed, dict):
            state[result_key] = None
            state[thread_key] = None
            return completed

        def run_auto_job():
            try:
                state[result_key] = self._run_daytrade_auto_once(market=market_key.upper())
            except Exception as exc:
                state[result_key] = {
                    "executed": False,
                    "status": "error",
                    "message": str(exc),
                }

        state[started_key] = time.time()
        state[result_key] = None
        thread = threading.Thread(
            target=self._account_worker_target(run_auto_job),
            daemon=True,
            name=f"trading-{market_key}-auto-worker",
        )
        state[thread_key] = thread
        thread.start()
        return {
            "executed": False,
            "running": True,
            "elapsed_sec": 0,
            "message": f"{'미장' if market_key == 'us' else '국장'} 후보 탐색을 백그라운드에서 시작",
        }

    def _us_auto_enabled(self):
        if DAYTRADE_HARD_LOCKED:
            return False
        if self._daytrade_feature_enabled() is False:
            return False
        modern = str(self.get_config("daytrade_us_auto_enabled", "")).lower()
        legacy = str(self.get_config("us_daytrade_auto_enabled", "")).lower()
        if modern in ["true", "false"]:
            return modern == "true"
        if legacy in ["true", "false"]:
            return legacy == "true"
        return False

    def _us_exit_watch_enabled(self):
        if DAYTRADE_HARD_LOCKED:
            return False
        if self._daytrade_feature_enabled() is False:
            return False
        modern = str(self.get_config("daytrade_us_exit_watch_enabled", "")).lower()
        legacy = str(self.get_config("us_daytrade_exit_watch_enabled", "")).lower()
        if modern in ["true", "false"]:
            return modern == "true"
        if legacy in ["true", "false"]:
            return legacy == "true"
        return True

    def _daytrade_feature_enabled(self):
        uid = self._current_user_id()
        if not uid or not self._current_user_is_admin(uid):
            return False
        if DAYTRADE_HARD_LOCKED:
            return False
        if PAPER_DAYTRADE_FULL_ACCESS:
            return True
        return str(self.get_config("daytrade_feature_enabled", "false") or "false").lower() in ("1", "true", "yes", "y", "on")

    def _kr_exit_watch_effective_enabled(self):
        if self._daytrade_feature_enabled() is False:
            return False
        auto_enabled = str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true"
        exit_watch_enabled = str(self.get_config("daytrade_exit_watch_enabled", "false")).lower() == "true"
        return auto_enabled and exit_watch_enabled

    def _us_exit_watch_effective_enabled(self):
        return self._us_auto_enabled() and self._us_exit_watch_enabled()

    def _run_daytrade_auto_once(self, market="KS"):
        if DAYTRADE_HARD_LOCKED:
            return {"executed": False, "message": DAYTRADE_LOCK_MESSAGE, "hard_locked": True}
        engine = self.daytrade_engine
        if str(market or "KS").upper() == "US":
            enabled = self._us_auto_enabled()
            seed = float(self.get_config("daytrade_us_default_seed", self.get_config("daytrade_default_seed", "5000000")) or 5000000)
        else:
            enabled = self._daytrade_feature_enabled() and str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true"
            seed = float(self.get_config("daytrade_default_seed", "5000000") or 5000000)
        if enabled is False:
            return {"executed": False, "message": f"{'미장' if str(market or 'KS').upper() == 'US' else '국장'} 단타 자동매매 비활성"}
        result = engine.auto_cycle(requested_seed=seed, market=market)
        return result or {"executed": False, "message": f"{'미장' if str(market or 'KS').upper() == 'US' else '국장'} 단타 자동매매 결과 없음"}

    def _loc_reservation_verify_target(self):
        try:
            return max(3, int(float(self.get_config("loc_reservation_verify_target", "3") or 3)))
        except Exception:
            return 3

    def _loc_reservation_rebuild_cooldown_seconds(self):
        try:
            return max(60, int(float(self.get_config("loc_reservation_rebuild_cooldown_sec", "180") or 180)))
        except Exception:
            return 180

    def _loc_reservation_rebuild_cooldown_remaining(self):
        try:
            until_ts = float(self.get_config("loc_reservation_rebuild_cooldown_until_ts", "0") or 0)
        except Exception:
            until_ts = 0.0
        return max(0.0, until_ts - time.time())

    def _set_loc_reservation_rebuild_cooldown(self, reason=""):
        seconds = self._loc_reservation_rebuild_cooldown_seconds()
        until_ts = time.time() + seconds
        self.set_config(
            "loc_reservation_rebuild_cooldown_until_ts",
            f"{until_ts:.3f}",
            description="LOC reservation rebuild cooldown timestamp",
        )
        self.set_config(
            "loc_reservation_rebuild_cooldown_reason",
            str(reason or ""),
            description="LOC reservation rebuild cooldown reason",
        )
        return seconds

    def _clear_loc_reservation_rebuild_cooldown(self):
        self.set_config(
            "loc_reservation_rebuild_cooldown_until_ts",
            "0",
            description="Clear LOC reservation rebuild cooldown timestamp",
        )

    def _loc_reservation_verification_defaults(self):
        return {
            "loc_reservation_verified_date": "",
            "loc_reservation_verified_version": "",
            "loc_reservation_verified_signature": "",
            "loc_reservation_verified_streak": 0,
            "loc_reservation_verified_target": self._loc_reservation_verify_target(),
            "loc_reservation_verified_complete": False,
            "loc_reservation_verified_last_at": "",
            "loc_reservation_verified_failure_reason": "",
        }

    def _normalize_loc_reservation_verification_state(self, values):
        defaults = self._loc_reservation_verification_defaults()
        data = {**defaults, **(values or {})}
        for key in (
            "loc_reservation_verified_date",
            "loc_reservation_verified_version",
            "loc_reservation_verified_signature",
            "loc_reservation_verified_last_at",
            "loc_reservation_verified_failure_reason",
        ):
            data[key] = str(data.get(key, "") or "")
        for key in ("loc_reservation_verified_streak", "loc_reservation_verified_target"):
            try:
                data[key] = int(float(data.get(key, defaults.get(key, 0)) or 0))
            except Exception:
                data[key] = int(defaults.get(key, 0) or 0)
        complete_raw = data.get("loc_reservation_verified_complete", False)
        if isinstance(complete_raw, bool):
            data["loc_reservation_verified_complete"] = complete_raw
        else:
            data["loc_reservation_verified_complete"] = str(complete_raw or "").lower() in ("1", "true", "yes", "y", "on")
        return data

    def _loc_reservation_verification_state(self):
        state = self._worker_state()
        defaults = self._loc_reservation_verification_defaults()
        values = {}
        for key, default in defaults.items():
            stored = self.get_config(key, _CONFIG_MISSING)
            if stored is _CONFIG_MISSING:
                stored = state.get(key, default)
            values[key] = stored
        normalized = self._normalize_loc_reservation_verification_state(values)
        state.update(normalized)
        return normalized

    def _set_loc_reservation_verification_state(self, updates):
        normalized = self._normalize_loc_reservation_verification_state(updates)
        self._worker_state().update(normalized)
        for key, value in normalized.items():
            if isinstance(value, bool):
                stored = "true" if value else "false"
            else:
                stored = str(value if value is not None else "")
            self.set_config(key, stored, description="LOC reservation verification state")
        return normalized

    def _loc_reservation_verified_done(self, schedule_key):
        state = self._loc_reservation_verification_state()
        target = self._loc_reservation_verify_target()
        streak = int(state.get("loc_reservation_verified_streak", 0) or 0)
        return (
            str(state.get("loc_reservation_verified_date", "") or "") == str(schedule_key or "")
            and str(state.get("loc_reservation_verified_version", "") or "") == _LOC_RESERVATION_VERIFY_VERSION
            and streak >= target
            and str(state.get("loc_reservation_verified_signature", "") or "") != ""
        )

    def _record_loc_reservation_verification(self, schedule_key, buy_result, sell_result, rebuild_result=None, verify_only=False):
        state = self._loc_reservation_verification_state()
        target = self._loc_reservation_verify_target()
        signature = _loc_reservation_verification_signature(buy_result, sell_result)
        rebuild_executed = bool((rebuild_result or {}).get("executed", False))
        passed = (
            bool(verify_only)
            and rebuild_executed is False
            and _loc_result_verified_for_streak(buy_result)
            and _loc_result_verified_for_streak(sell_result)
        )
        if passed:
            prev_date = str(state.get("loc_reservation_verified_date", "") or "")
            prev_signature = str(state.get("loc_reservation_verified_signature", "") or "")
            prev_streak = int(state.get("loc_reservation_verified_streak", 0) or 0)
            streak = prev_streak + 1 if prev_date == schedule_key and prev_signature == signature else 1
            self._set_loc_reservation_verification_state({
                "loc_reservation_verified_date": schedule_key,
                "loc_reservation_verified_version": _LOC_RESERVATION_VERIFY_VERSION,
                "loc_reservation_verified_signature": signature,
                "loc_reservation_verified_streak": streak,
                "loc_reservation_verified_target": target,
                "loc_reservation_verified_complete": streak >= target,
                "loc_reservation_verified_last_at": _kst_now().strftime("%Y-%m-%d %H:%M:%S"),
                "loc_reservation_verified_failure_reason": "",
            })
            return {
                "passed": True,
                "complete": streak >= target,
                "streak": streak,
                "target": target,
                "signature": signature,
                "message": f"LOC 예약 {streak}/{target}회 연속 일치 검증",
            }

        reasons = []
        buy_reason = _loc_result_failure_reason(buy_result, "buy")
        sell_reason = _loc_result_failure_reason(sell_result, "sell")
        if buy_reason:
            reasons.append(buy_reason)
        if sell_reason:
            reasons.append(sell_reason)
        if rebuild_executed:
            reasons.append("rebuild_executed")
        if verify_only is False:
            reasons.append("not_verification_pass")
        reason = "; ".join(reasons) or "verification_not_clean"
        self._set_loc_reservation_verification_state({
            "loc_reservation_verified_date": schedule_key,
            "loc_reservation_verified_version": _LOC_RESERVATION_VERIFY_VERSION,
            "loc_reservation_verified_signature": signature,
            "loc_reservation_verified_streak": 0,
            "loc_reservation_verified_target": target,
            "loc_reservation_verified_complete": False,
            "loc_reservation_verified_last_at": _kst_now().strftime("%Y-%m-%d %H:%M:%S"),
            "loc_reservation_verified_failure_reason": reason,
        })
        return {
            "passed": False,
            "complete": False,
            "streak": 0,
            "target": target,
            "signature": signature,
            "message": f"LOC 예약 연속 검증 리셋: {reason}",
            "reason": reason,
        }

    def _verify_loc_reservations_now(self, engine, schedule_key):
        """Verify broker echo immediately after a rebuild without submitting new orders."""
        target = self._loc_reservation_verify_target()
        passes = []
        final_verification = {
            "passed": False,
            "complete": False,
            "streak": 0,
            "target": target,
            "message": "예약 검증 전",
        }
        last_buy = {}
        last_sell = {}
        for attempt in range(target):
            if attempt > 0:
                time.sleep(1.0)
            if self._callable_accepts_kwarg(getattr(engine, "schedule_loc_buys", None), "allow_new_orders"):
                last_buy = engine.schedule_loc_buys(allow_new_orders=False)
            else:
                last_buy = engine.schedule_loc_buys()
            if self._callable_accepts_kwarg(getattr(engine, "schedule_loc_sells", None), "allow_new_orders"):
                last_sell = engine.schedule_loc_sells(allow_new_orders=False)
            else:
                last_sell = engine.schedule_loc_sells()
            final_verification = self._record_loc_reservation_verification(
                schedule_key,
                last_buy,
                last_sell,
                {"executed": False},
                verify_only=True,
            )
            passes.append({
                "attempt": attempt + 1,
                "verification": dict(final_verification),
                "buy_status": (last_buy or {}).get("status", ""),
                "buy_expected_count": int(float((last_buy or {}).get("expected_count", 0) or 0)),
                "buy_missing_count": int(float((last_buy or {}).get("missing_count", 0) or 0)),
                "buy_error_count": int(float((last_buy or {}).get("error_count", 0) or 0)),
                "sell_status": (last_sell or {}).get("status", ""),
                "sell_expected_count": int(float((last_sell or {}).get("expected_count", 0) or 0)),
                "sell_missing_count": int(float((last_sell or {}).get("missing_count", 0) or 0)),
                "sell_error_count": int(float((last_sell or {}).get("error_count", 0) or 0)),
            })
            if final_verification.get("passed") is False:
                break
            if final_verification.get("complete"):
                break
        return {
            **final_verification,
            "passes": passes,
            "buy": last_buy or {},
            "sell": last_sell or {},
        }

    def _loc_reservation_lock_name(self):
        return "stock8_loc_reservation_rebuild"

    @contextlib.contextmanager
    def _loc_reservation_lock(self, timeout_sec=1):
        depth = int(getattr(self, "_loc_reservation_lock_depth", 0) or 0)
        if depth > 0:
            self._loc_reservation_lock_depth = depth + 1
            try:
                yield True
            finally:
                self._loc_reservation_lock_depth = depth
            return

        conn = None
        acquired = False
        process_lock_acquired = False
        lock_name = self._loc_reservation_lock_name()

        def _cfg_get(cfg, key, default=None):
            try:
                if hasattr(cfg, key):
                    return getattr(cfg, key)
            except Exception:
                pass
            try:
                return cfg.get(key, default)
            except Exception:
                return default

        try:
            try:
                import pymysql
                db_cfg = wiz.config("database").get("trading")
                conn = pymysql.connect(
                    host=_cfg_get(db_cfg, "host", "127.0.0.1"),
                    port=int(_cfg_get(db_cfg, "port", 3306) or 3306),
                    user=_cfg_get(db_cfg, "user", ""),
                    password=_cfg_get(db_cfg, "password", ""),
                    database=_cfg_get(db_cfg, "database", ""),
                    charset=_cfg_get(db_cfg, "charset", "utf8mb4"),
                    connect_timeout=3,
                    read_timeout=max(5, int(timeout_sec or 1) + 5),
                    write_timeout=5,
                    autocommit=True,
                )
                with conn.cursor() as cur:
                    cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, int(timeout_sec or 0)))
                    row = cur.fetchone()
                    acquired = bool(row and int(row[0] or 0) == 1)
                if acquired:
                    self._loc_reservation_lock_depth = 1
            except Exception:
                acquired = False
            if acquired is False:
                try:
                    process_lock_acquired = _LOC_RESERVATION_PROCESS_LOCK.acquire(timeout=max(0, int(timeout_sec or 0)))
                    acquired = process_lock_acquired
                    if acquired:
                        self._loc_reservation_lock_depth = 1
                except Exception:
                    acquired = False
            yield acquired
        finally:
            if acquired and conn is not None:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass
            if acquired:
                self._loc_reservation_lock_depth = 0
            if process_lock_acquired:
                try:
                    _LOC_RESERVATION_PROCESS_LOCK.release()
                except Exception:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _loc_reservation_locked_result(self, reason=""):
        now = _kst_now()
        schedule_key = _loc_schedule_key(now)
        schedule_window = _loc_reservation_window_label(now)
        scheduled_at = _loc_reservation_next_start_label()
        message = "다른 예약 검증/취소/재예약 작업이 진행 중이라 이번 호출은 건너뜁니다. 기존 작업이 끝난 뒤 다음 5분 검증에서 다시 확인합니다."
        return {
            "enabled": True,
            "executed": False,
            "scheduled": False,
            "waiting": True,
            "locked": True,
            "status": "locked",
            "reason": reason,
            "scheduled_at": scheduled_at,
            "schedule_window": schedule_window,
            "schedule_key": schedule_key,
            "verified": False,
            "verification_complete": False,
            "message": message,
            "verification": {
                "passed": False,
                "complete": False,
                "streak": 0,
                "target": self._loc_reservation_verify_target(),
                "reason": "reservation_lock_held",
                "message": message,
            },
            "buy": {"enabled": True, "scheduled": False, "status": "locked", "message": message},
            "sell": {"enabled": True, "scheduled": False, "status": "locked", "message": message},
            "rebuild": {"executed": False, "status": "locked", "message": message, "symbols": []},
        }

    def run_firegate_reverse_moc(self):
        """LIVE only: the MOC sell of a FireGate reverse-mode first day. KIS
        takes MOC (ORD_DVSN 33) only as a regular order in the US session,
        never as a reservation. Same switches as the LOC automation."""
        if PAPER_MODE:
            return {"status": "skipped", "message": "모의투자는 MOC 주문 미지원"}
        if str(self.get_config("auto_trade_enabled", "false") or "false").lower() != "true":
            return {"status": "off", "message": "무한매수 매매 OFF"}
        if str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() != "true":
            return {"status": "off", "message": "LOC 자동 예약 비활성"}
        return self.engine.run_firegate_reverse_moc()

    def run_due_loc_automation(self, force=False, reason="worker", verify=False, symbols=None):
        if PAPER_MODE:
            # Scheduler/API entry points must share the worker's capability
            # gate, including force/verify calls. Never log these as attempts.
            return self._poll_or_start_loc_automation({}, verify=verify, reason=reason)
        with self._loc_reservation_lock(timeout_sec=1) as acquired:
            if acquired is False:
                return self._loc_reservation_locked_result(reason=reason)
            return self._run_due_loc_automation_unlocked(force=force, reason=reason, verify=verify, symbols=symbols)

    def _run_due_loc_automation_unlocked(self, force=False, reason="worker", verify=False, symbols=None):
        """한투 미국주식 예약주문 가능시간에 무한매수 LOC 예약을 검증/복구한다."""
        symbols = [str(symbol or "").upper().strip() for symbol in (symbols or []) if str(symbol or "").strip()]
        symbols = list(dict.fromkeys(symbols))
        symbol_filter = symbols[0] if len(symbols) == 1 else ""
        now = _kst_now()
        schedule_key = _loc_schedule_key(now)
        market_day = now - _dt.timedelta(days=1) if now.hour < 7 else now
        schedule_window = _loc_reservation_window_label(now)
        scheduled_at = _loc_reservation_next_start_label()
        verify_only = bool(verify or "reservation_verify" in str(reason or ""))
        auto_trade_enabled = str(self.get_config("auto_trade_enabled", "false") or "false").lower() == "true"
        loc_enabled = str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() == "true"
        if auto_trade_enabled is False:
            return {"enabled": False, "executed": False, "message": "무한매수 매매 OFF"}
        if loc_enabled is False:
            return {"enabled": False, "executed": False, "message": "LOC 자동 예약 비활성"}
        if self.get_config('kis_reservation_pending', ''):
            try:
                cleared = self.broker_api.clear_definite_reservation_rejection()
            except Exception:
                cleared = None
            if cleared:
                self.engine._log_event(str(cleared.get('symbol', '') or 'SYSTEM'), "", "LOC_RESERVATION_REJECTION_CLEARED",
                                       message="KIS가 명확히 거절한 예약이라 접수 대기 표시를 해제했습니다: "
                                               + str((cleared.get('response') or {}).get('msg1', ''))[:120])
        if self.get_config('kis_reservation_pending', ''):
            state = self._worker_state()
            if time.time() - state.get('pending_inspected_at', 0) >= 300:
                state['pending_inspected_at'] = time.time()
                try:
                    state['pending_inspection'] = self.broker_api.inspect_pending_reservation()
                except Exception as exc:
                    state['pending_inspection'] = {'status': 'query_failed', 'message': '접수 여부 자동 조회 실패: ' + str(exc)[:160]}
            return {"enabled": True, "executed": False, "waiting": True,
                    "blocked": True, "status": "reconciliation_required",
                    "message": state.get('pending_inspection', {}).get('message', '예약·주문·체결 자동 대조 대기'),
                    "schedule_window": schedule_window}
        if market_day.weekday() >= 5:
            return {"enabled": True, "executed": False, "waiting": True, "message": "주말이라 LOC 자동 예약 대기 중입니다.", "scheduled_at": scheduled_at, "schedule_window": schedule_window}
        try:
            # The reservation books the US session dated market_day (the KST
            # date), so look that date up as is. us_market_holiday_label()
            # shifts to ET and reads the day before at KST 10:00-13:59 (12:59
            # in summer time). The table is a KisApi class constant: it is
            # there for any broker and on a KisApi object built before a reload.
            holidays = getattr(self.kis_api, "US_MARKET_HOLIDAYS", None) or {}
            holiday = str(holidays.get(market_day.strftime("%Y-%m-%d"), "") or "")
            if holiday:
                return {
                    "enabled": True,
                    "executed": False,
                    "waiting": True,
                    "message": f"미국 휴장일({holiday})이라 LOC 자동 예약을 대기합니다.",
                    "scheduled_at": f"다음 미국 거래일 {scheduled_at}",
                    "schedule_window": schedule_window,
                    "holiday": holiday,
                }
        except Exception:
            pass
        window_state = _loc_reservation_window_state(now)
        if window_state != "open":
            if window_state == "before":
                message = f"{schedule_window} 전이라 LOC 자동 예약 대기 중입니다."
            else:
                message = f"{schedule_window} 예약 접수시간이 지나 다음 예약 가능시간까지 대기합니다."
            return {"enabled": True, "executed": False, "waiting": True, "message": message, "scheduled_at": scheduled_at, "schedule_window": schedule_window}

        if verify_only and force is False:
            cooldown_remaining = self._loc_reservation_rebuild_cooldown_remaining()
            if cooldown_remaining > 0:
                cooldown_remaining_sec = int(cooldown_remaining + 0.999)
                self._set_loc_reservation_verification_state({
                    "loc_reservation_verified_date": schedule_key,
                    "loc_reservation_verified_version": _LOC_RESERVATION_VERIFY_VERSION,
                    "loc_reservation_verified_signature": "",
                    "loc_reservation_verified_streak": 0,
                    "loc_reservation_verified_target": self._loc_reservation_verify_target(),
                    "loc_reservation_verified_complete": False,
                    "loc_reservation_verified_last_at": _kst_now().strftime("%Y-%m-%d %H:%M:%S"),
                    "loc_reservation_verified_failure_reason": "broker_echo_cooldown",
                })
                message = f"방금 예약한 주문의 브로커 반영 대기 중입니다. {cooldown_remaining_sec}초 뒤 다시 FireGate 기준으로 검증합니다."
                cooldown_result = {
                    "enabled": True,
                    "scheduled": False,
                    "status": "cooldown_wait",
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "verified": False,
                    "message": message,
                    "cooldown": True,
                    "cooldown_remaining_sec": cooldown_remaining_sec,
                }
                verification = {
                    "passed": False,
                    "complete": False,
                    "streak": 0,
                    "target": self._loc_reservation_verify_target(),
                    "message": "브로커 예약 반영 대기 중이라 이번 검증은 보류했습니다.",
                    "reason": "broker_echo_cooldown",
                }
                return {
                    "enabled": True,
                    "executed": False,
                    "verified": False,
                    "verification_complete": False,
                    "waiting": True,
                    "status": "cooldown_wait",
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "message": message,
                    "verification": verification,
                    "buy": dict(cooldown_result),
                    "sell": dict(cooldown_result),
                    "rebuild": {
                        "executed": False,
                        "message": message,
                        "attempt_count": int(float(self.get_config("loc_reservation_rebuild_attempts", "0") or 0)),
                        "threshold": max(1, int(float(self.get_config("loc_reservation_rebuild_threshold", "3") or 3))),
                        "symbols": [],
                        "cooldown": True,
                        "cooldown_remaining_sec": cooldown_remaining_sec,
                    },
                }

        engine = self.engine
        buy_last_date = str(self.get_config("loc_buy_auto_schedule_last_date", "") or "")
        sell_last_date = str(self.get_config("loc_auto_schedule_last_date", "") or "")
        buy_result = {
            "enabled": True,
            "scheduled": False,
            "message": "오늘 LOC 자동 예약매수는 이미 접수했습니다." if buy_last_date == schedule_key and force is False else "LOC 자동 예약매수 대상 없음",
            "scheduled_at": scheduled_at,
            "schedule_window": schedule_window,
            "schedule_key": schedule_key,
        }
        sell_result = {
            "enabled": True,
            "scheduled": False,
            "message": "오늘 LOC 자동 예약매도는 이미 접수했습니다." if sell_last_date == schedule_key else "LOC 자동 예약매도 대상 없음",
            "scheduled_at": scheduled_at,
            "schedule_window": schedule_window,
            "schedule_key": schedule_key,
        }

        buy_attempted = False
        sell_attempted = False
        rebuild_result = {
            "executed": False,
            "message": "재예약 조건 미충족",
            "attempt_count": 0,
            "threshold": int(float(self.get_config("loc_reservation_rebuild_threshold", "3") or 3)),
            "symbols": [],
        }
        verification_result = {
            "passed": False,
            "complete": False,
            "streak": int(self._loc_reservation_verification_state().get("loc_reservation_verified_streak", 0) or 0),
            "target": self._loc_reservation_verify_target(),
            "message": "예약 검증 전",
        }

        if force and verify_only is False:
            try:
                external_result, firegate_result = self._run_loc_reservation_pre_sync(symbol_filter=symbol_filter)
                if self._callable_accepts_kwarg(getattr(engine, "rebuild_loc_reservations", None), "symbols"):
                    raw_rebuild = engine.rebuild_loc_reservations(symbols=symbols)
                else:
                    raw_rebuild = engine.rebuild_loc_reservations()
                cooldown_sec = 0
                post_rebuild_verification = {"passed": False, "complete": False, "streak": 0, "target": self._loc_reservation_verify_target(), "message": "강제 재예약 후 검증 전"}
                status = str((raw_rebuild or {}).get("status", "") or "").lower()
                if status == "completed":
                    self.set_config("loc_buy_auto_schedule_last_date", schedule_key, description="Last auto LOC buy schedule date")
                    self.set_config("loc_auto_schedule_last_date", schedule_key, description="Last auto LOC sell schedule date")
                    self.set_config("loc_reservation_rebuild_attempts", "0", description="Reset LOC reservation rebuild attempt count")
                    post_rebuild_verification = self._verify_loc_reservations_now(engine, schedule_key)
                    if post_rebuild_verification.get("complete"):
                        self._clear_loc_reservation_rebuild_cooldown()
                    else:
                        cooldown_sec = self._set_loc_reservation_rebuild_cooldown("forced_rebuild")
                else:
                    cooldown_sec = self._set_loc_reservation_rebuild_cooldown("forced_rebuild")
                return {
                    "enabled": True,
                    "executed": True,
                    "scheduled": True,
                    "forced": True,
                    "reason": reason,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "status": status or "completed",
                    "message": (str((raw_rebuild or {}).get("message", "") or "예약 재검증 — FireGate 기준 차단으로 취소·재예약하지 않음")
                                if (raw_rebuild or {}).get("status") == "firegate_blocked"
                                else "예약 재검증 — 기존 예약 전체 취소 후 FireGate 기준 재예약"),
                    "verification": post_rebuild_verification,
                    "external_cycle_sync": external_result,
                    "firegate_sync": firegate_result,
                    "rebuild": raw_rebuild or {},
                    "rebuild_cooldown_sec": cooldown_sec,
                }
            except Exception as e:
                return {
                    "enabled": True,
                    "executed": False,
                    "scheduled": False,
                    "forced": True,
                    "reason": reason,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "status": "error",
                    "message": str(e),
                    "error_count": 1,
                    "errors": [{"reason": str(e)}],
                }

        if verify_only or force or buy_last_date != schedule_key:
            buy_attempted = True
            try:
                external_result, firegate_result = self._run_loc_reservation_pre_sync(symbol_filter=symbol_filter)
                buy_fn = getattr(engine, "schedule_loc_buys", None)
                buy_kwargs = {}
                if symbol_filter and self._callable_accepts_kwarg(buy_fn, "symbol_filter"):
                    buy_kwargs["symbol_filter"] = symbol_filter
                if self._callable_accepts_kwarg(buy_fn, "allow_new_orders"):
                    buy_kwargs["allow_new_orders"] = not verify_only
                raw_buy_result = buy_fn(**buy_kwargs)
                buy_result = {
                    "enabled": True,
                    "scheduled": True,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "forced": bool(force and verify_only is False),
                    "verified": bool(verify_only),
                    "reason": reason,
                    "external_cycle_sync": external_result,
                    "firegate_sync": firegate_result,
                    **(raw_buy_result or {}),
                }
                if _loc_schedule_mark_done(raw_buy_result):
                    self.set_config("loc_buy_auto_schedule_last_date", schedule_key, description="Last auto LOC buy schedule date")
                elif force and buy_last_date == schedule_key:
                    self.set_config("loc_buy_auto_schedule_last_date", "", description="Reset incomplete auto LOC buy schedule date")
            except Exception as e:
                buy_result = {
                    "enabled": True,
                    "scheduled": False,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "forced": bool(force and verify_only is False),
                    "verified": bool(verify_only),
                    "status": "error",
                    "error_count": 1,
                    "message": str(e),
                    "orders": [],
                    "errors": [{"reason": str(e)}],
                }

        if verify_only or force or sell_last_date != schedule_key:
            sell_attempted = True
            try:
                sell_fn = getattr(engine, "schedule_loc_sells", None)
                sell_kwargs = {}
                if symbol_filter and self._callable_accepts_kwarg(sell_fn, "symbol_filter"):
                    sell_kwargs["symbol_filter"] = symbol_filter
                if self._callable_accepts_kwarg(sell_fn, "allow_new_orders"):
                    sell_kwargs["allow_new_orders"] = not verify_only
                raw_sell_result = sell_fn(**sell_kwargs)
                sell_result = {
                    "enabled": True,
                    "scheduled": True,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "forced": bool(force and verify_only is False),
                    "verified": bool(verify_only),
                    "reason": reason,
                    **(raw_sell_result or {}),
                }
                if _loc_schedule_mark_done(raw_sell_result):
                    self.set_config("loc_auto_schedule_last_date", schedule_key, description="Last auto LOC sell schedule date")
                elif force and sell_last_date == schedule_key:
                    self.set_config("loc_auto_schedule_last_date", "", description="Reset incomplete auto LOC sell schedule date")
            except Exception as e:
                sell_result = {
                    "enabled": True,
                    "scheduled": False,
                    "scheduled_at": scheduled_at,
                    "schedule_window": schedule_window,
                    "schedule_key": schedule_key,
                    "forced": bool(force and verify_only is False),
                    "verified": bool(verify_only),
                    "status": "error",
                    "error_count": 1,
                    "message": str(e),
                    "orders": [],
                    "errors": [{"reason": str(e)}],
                }

        if buy_attempted or sell_attempted:
            try:
                buy_done = True if buy_attempted is False else _loc_schedule_mark_done(buy_result)
                sell_done = True if sell_attempted is False else _loc_schedule_mark_done(sell_result)
                problem_symbols = _loc_schedule_problem_symbols(buy_result, sell_result)
                incomplete = (buy_done and sell_done) is False
                force_rebuild = _loc_schedule_force_rebuild(buy_result, sell_result)
                threshold = max(1, int(float(self.get_config("loc_reservation_rebuild_threshold", "3") or 3)))
                if force_rebuild or (force and verify_only is False):
                    threshold = 1
                if verify_only:
                    threshold = 1
                attempt_count = 0
                new_order_count = _loc_result_new_order_count(buy_result, sell_result)
                if new_order_count > 0:
                    self._set_loc_reservation_rebuild_cooldown("new_orders_submitted")
                broker_snapshot_empty = (
                    verify_only
                    and _loc_result_all_missing_without_broker_signal(buy_result)
                    and _loc_result_all_missing_without_broker_signal(sell_result)
                )
                if broker_snapshot_empty:
                    rebuild_result = {
                        "executed": False,
                        "status": "broker_query_empty",
                        "message": "브로커 예약조회가 매수/매도 모두 0건으로 응답해 자동 전체 재예약을 보류했습니다. 다음 주기에 다시 조회합니다.",
                        "attempt_count": int(float(self.get_config("loc_reservation_rebuild_attempts", "0") or 0)),
                        "threshold": threshold,
                        "symbols": problem_symbols,
                        "force_rebuild": False,
                        "broker_query_empty": True,
                    }
                elif incomplete and problem_symbols and not (force and verify_only is False):
                    # A partial plan is not evidence that accepted orders are
                    # wrong. In particular insufficient buying power must not
                    # cancel valid sell reservations every heartbeat. Rebuild
                    # is an explicit user action handled by the force path.
                    rebuild_result = {
                        "executed": False,
                        "status": "partial_plan_preserved",
                        "message": "일부 예약 미완료: 기존 접수 주문은 유지합니다. 예산·조회 오류를 확인하며 자동 전체 취소·재예약하지 않습니다.",
                        "attempt_count": 0,
                        "threshold": threshold,
                        "symbols": problem_symbols,
                        "force_rebuild": False,
                    }
                elif incomplete and problem_symbols:
                    cooldown_remaining = self._loc_reservation_rebuild_cooldown_remaining()
                    if cooldown_remaining > 0 and force_rebuild is False and bool(force and verify_only is False) is False:
                        attempt_count = int(float(self.get_config("loc_reservation_rebuild_attempts", "0") or 0))
                        cooldown_remaining_sec = int(cooldown_remaining + 0.999)
                        rebuild_result = {
                            "executed": False,
                            "message": f"방금 예약한 주문의 브로커 반영 대기 중입니다. {cooldown_remaining_sec}초 뒤에도 FireGate와 다르면 전체 취소 후 재예약합니다.",
                            "attempt_count": attempt_count,
                            "threshold": threshold,
                            "symbols": problem_symbols,
                            "force_rebuild": force_rebuild,
                            "cooldown": True,
                            "cooldown_remaining_sec": cooldown_remaining_sec,
                            "new_order_count": new_order_count,
                        }
                    else:
                        attempt_count = int(float(self.get_config("loc_reservation_rebuild_attempts", "0") or 0)) + 1
                        self.set_config(
                            "loc_reservation_rebuild_attempts",
                            str(attempt_count),
                            description="Consecutive incomplete LOC reservation verification count",
                        )
                        rebuild_result = {
                            "executed": False,
                            "message": (
                                "FireGate 외 예약/초과 예약 감지 — 전체 취소 후 즉시 재예약"
                                if force_rebuild else
                                "예약 재검증 실패 — 기존 예약 전체 취소 후 즉시 재예약"
                                if force and verify_only is False else
                                f"LOC 예약 누락 감지 {attempt_count}/{threshold}회 — 임계치 도달 시 전체 취소 후 재예약"
                            ),
                            "attempt_count": attempt_count,
                            "threshold": threshold,
                            "symbols": problem_symbols,
                            "force_rebuild": force_rebuild or bool(force and verify_only is False),
                        }
                        if attempt_count >= threshold:
                            raw_rebuild = engine.rebuild_loc_reservations(problem_symbols)
                            cooldown_sec = self._set_loc_reservation_rebuild_cooldown("rebuild_executed")
                            rebuild_result = {
                                "executed": True,
                                "message": "반복 누락으로 활성 예약 전체 취소 후 재예약 실행",
                                "attempt_count": attempt_count,
                                "threshold": threshold,
                                "symbols": problem_symbols,
                                "cooldown_sec": cooldown_sec,
                                **(raw_rebuild or {}),
                            }
                            self.set_config(
                                "loc_reservation_rebuild_attempts",
                                "0",
                                description="Reset LOC reservation rebuild attempt count",
                            )
                            if str((raw_rebuild or {}).get("status", "") or "").lower() == "completed":
                                self.set_config("loc_buy_auto_schedule_last_date", schedule_key, description="Last auto LOC buy schedule date")
                                self.set_config("loc_auto_schedule_last_date", schedule_key, description="Last auto LOC sell schedule date")
                else:
                    self.set_config(
                        "loc_reservation_rebuild_attempts",
                        "0",
                        description="Reset LOC reservation rebuild attempt count",
                    )
                    if new_order_count <= 0:
                        self._clear_loc_reservation_rebuild_cooldown()
                    rebuild_result = {
                        "executed": False,
                        "message": "LOC 예약 누락 없음",
                        "attempt_count": 0,
                        "threshold": threshold,
                        "symbols": problem_symbols,
                    }
            except Exception as e:
                rebuild_result = {
                    "executed": False,
                    "status": "error",
                    "message": str(e),
                    "attempt_count": int(float(self.get_config("loc_reservation_rebuild_attempts", "0") or 0)),
                    "threshold": int(float(self.get_config("loc_reservation_rebuild_threshold", "3") or 3)),
                    "symbols": _loc_schedule_problem_symbols(buy_result, sell_result),
                    "errors": [{"reason": str(e)}],
                }

            verification_result = self._record_loc_reservation_verification(
                schedule_key,
                buy_result,
                sell_result,
                rebuild_result,
                verify_only=verify_only,
            )

        executed = bool(
            int((buy_result or {}).get("scheduled_count", 0) or 0) > 0
            or int((buy_result or {}).get("already_scheduled_count", 0) or 0) > 0
            or int((sell_result or {}).get("scheduled_count", 0) or 0) > 0
            or int((sell_result or {}).get("already_scheduled_count", 0) or 0) > 0
            or bool((rebuild_result or {}).get("executed", False))
        )
        if buy_attempted or sell_attempted:
            try:
                import json as _json
                summary = {
                    "buy_attempted": buy_attempted,
                    "sell_attempted": sell_attempted,
                    "buy_status": (buy_result or {}).get("status", ""),
                    "buy_scheduled_count": (buy_result or {}).get("scheduled_count", 0),
                    "buy_already_scheduled_count": (buy_result or {}).get("already_scheduled_count", 0),
                    "buy_skipped_count": (buy_result or {}).get("skipped_count", 0),
                    "buy_error_count": (buy_result or {}).get("error_count", 0),
                    "buy_expected_count": (buy_result or {}).get("expected_count", 0),
                    "buy_missing_count": (buy_result or {}).get("missing_count", 0),
                    "sell_status": (sell_result or {}).get("status", ""),
                    "sell_scheduled_count": (sell_result or {}).get("scheduled_count", 0),
                    "sell_already_scheduled_count": (sell_result or {}).get("already_scheduled_count", 0),
                    "sell_error_count": (sell_result or {}).get("error_count", 0),
                    "sell_expected_count": (sell_result or {}).get("expected_count", 0),
                    "sell_missing_count": (sell_result or {}).get("missing_count", 0),
                    "rebuild_executed": (rebuild_result or {}).get("executed", False),
                    "rebuild_attempt_count": (rebuild_result or {}).get("attempt_count", 0),
                    "rebuild_symbols": (rebuild_result or {}).get("symbols", []),
                    "executed": executed,
                    "forced": bool(force and verify_only is False),
                    "verified": bool(verification_result.get("passed", False)),
                    "reason": reason,
                    "schedule_key": schedule_key,
                    "schedule_window": schedule_window,
                    "verification_streak": verification_result.get("streak", 0),
                    "verification_complete": verification_result.get("complete", False),
                }
                message = "LOC 자동 예약 점검 결과: " + _json.dumps(summary, ensure_ascii=False)
                engine._log_event("SYSTEM", "", "LOC_AUTOMATION_RUN", message=message[:1800])
            except Exception:
                pass
        return {"enabled": True, "executed": executed, "scheduled_at": scheduled_at, "schedule_window": schedule_window, "schedule_key": schedule_key, "forced": bool(force and verify_only is False), "verified": bool(verification_result.get("passed", False)), "verification_complete": verification_result.get("complete", False), "verification": verification_result, "buy": buy_result, "sell": sell_result, "rebuild": rebuild_result}

    def run_due_external_cycle_sync(self, force=False):
        """08:00-10:00 KST 사이 10분 단위로 브로커 체결을 사이클에 반영."""
        now = _kst_now()
        state = self._worker_state()
        in_window = _external_cycle_sync_window_open(now)
        if force is False and in_window is False:
            return {
                "enabled": True,
                "executed": False,
                "waiting": True,
                "message": "08:00-10:00 KST 자동 체결 동기화 시간 전입니다.",
                "scheduled_window": "08:00-10:00 KST",
            }

        bucket = f"{now.strftime('%Y-%m-%d')}-{now.hour:02d}-{now.minute // 10}"
        last_bucket = str(state.get("last_external_cycle_sync_bucket", "") or "")
        if force is False and last_bucket == bucket:
            return {
                "enabled": True,
                "executed": False,
                "cached": True,
                "message": "이번 10분 구간은 이미 체결 동기화를 확인했습니다.",
                "bucket": bucket,
            }

        try:
            if PAPER_MODE:
                # The history check queries every day x symbol x exchange, both
                # symbol and all-symbol views, three times. Reaching back to the
                # cycle start (09-09) meant ~1,300 PAPER gateway calls per run
                # every 10 minutes, starving the 09:00 KS session and failing on
                # the call-wait limit. Recent fills are enough: older ones are
                # booked, and LIVE's sync job already runs recent-only.
                result = self.engine.sync_external_cycle_trades(lookback_days=3, recent_only=True) or {}
            else:
                result = self.engine.sync_external_cycle_trades(lookback_days=7) or {}
            if _external_cycle_sync_verified(result):
                state["last_external_cycle_sync_bucket"] = bucket
                state["last_external_cycle_sync_error_ts"] = 0.0
                state["last_external_cycle_sync_verified_day"] = now.strftime("%Y-%m-%d")
            else:
                state["last_external_cycle_sync_error_ts"] = time.time()
            state["last_external_cycle_sync_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            try:
                import json as _json
                message = "외부 체결 자동 동기화 결과: " + _json.dumps(result, ensure_ascii=False)
                self.engine._log_event("SYSTEM", "", "EXTERNAL_CYCLE_SYNC_RUN", message=message[:1800])
            except Exception:
                pass
            return {
                "enabled": True,
                "executed": True,
                "scheduled_window": "08:00-10:00 KST",
                "bucket": bucket,
                **result,
            }
        except Exception as e:
            state["last_external_cycle_sync_error_ts"] = time.time()
            state["last_external_cycle_sync_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            return {
                "enabled": True,
                "executed": False,
                "status": "error",
                "message": str(e),
                "scheduled_window": "08:00-10:00 KST",
                "bucket": bucket,
            }

    def _background_maintenance_enabled(self):
        return str(self.get_config("background_maintenance_enabled", "true") or "true").lower() == "true"

    def _background_maintenance_interval_sec(self):
        try:
            return max(3600, int(float(self.get_config("background_maintenance_interval_sec", "21600") or 21600)))
        except Exception:
            return 21600

    # 10-21 order-log retention. Benchmark on a copy of the PAPER DB: the
    # grouped 주문 로그 page (count + 30 rows) took 0.5 s at 100k rows, 1.1 s
    # at 250k, 1.8 s at 500k and 5.7 s at 1M. Only automation noise and old
    # errors are trimmed; order and fill events (거래이력 is built from DT_
    # fills) are never deleted. Trimmed rows go to log-archive/*.jsonl.gz.
    _LOG_NOISE_SQL = ("(event_type LIKE '%\\_RUN' ESCAPE '\\' OR event_type LIKE '%SKIPPED%' "
                      "OR event_type LIKE '%ALREADY\\_SCHEDULED%' ESCAPE '\\' OR event_type LIKE '%MISSING\\_FOR\\_REBUILD%' ESCAPE '\\' "
                      "OR event_type LIKE '%MISMATCH%')")
    _LOG_ERROR_SQL = "(event_type LIKE '%ERROR%')"
    _LOG_NOISE_DAYS = 14
    _LOG_ERROR_DAYS = 60
    _LOG_SOFT_CAP = 60000
    _LOG_CAP_NOISE_DAYS = 3
    # 10-29: the LOC retry loop wrote the same skip/error line hundreds of
    # times a day (LIVE 10-22: 593 IB_LOC_BUY_ERROR rows, 154 distinct). For
    # finished days only the first and last of each repeated noise/error line
    # (same day, event, symbol and message before " | ") are kept.
    _LOG_DEDUPE_KEY = ("substr(created,1,10), event_type, coalesce(symbol,''), "
                       "CASE WHEN instr(coalesce(message,''),' | ')>0 THEN substr(message,1,instr(message,' | ')-1) "
                       "ELSE coalesce(message,'') END")
    _LOG_VACUUM_FREE_RATIO = 0.25
    _LOG_VACUUM_MIN_FREE_BYTES = 2 * 1024 * 1024

    def _trim_trade_logs(self, now=None):
        import gzip
        now = now or _kst_now()
        db = self.db("trade_log")
        raw = getattr(db, "_db", db)
        database = raw.orm._meta.database

        def cutoff(days):
            return (now - _dt.timedelta(days=days)).strftime("%Y-%m-%d")

        plans = [(self._LOG_NOISE_SQL, cutoff(self._LOG_NOISE_DAYS)), (self._LOG_ERROR_SQL, cutoff(self._LOG_ERROR_DAYS))]
        archive_dir = _os.path.join(_os.path.dirname(_os.path.abspath(database.database)), "log-archive")
        removed = 0
        deduped = 0
        vacuumed = False

        def archive(rows):
            _os.makedirs(archive_dir, exist_ok=True)
            path = _os.path.join(archive_dir, f"trade_log-{now.strftime('%Y%m%d')}.jsonl.gz")
            with gzip.open(path, "at", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(_json.dumps(row, ensure_ascii=False, default=str) + "\n")

        raw._db_enter()
        try:
            for step in range(2):
                for where, before in plans:
                    cursor = database.execute_sql(f'SELECT * FROM "trade_log" WHERE {where} AND created < ?', (before,))
                    columns = [c[0] for c in cursor.description]
                    rows = [dict(zip(columns, r)) for r in cursor.fetchall()]
                    if not rows:
                        continue
                    archive(rows)
                    database.execute_sql(f'DELETE FROM "trade_log" WHERE {where} AND created < ?', (before,))
                    removed += len(rows)
                total = database.execute_sql('SELECT count(*) FROM "trade_log"').fetchone()[0]
                if step == 0 and total > self._LOG_SOFT_CAP:
                    plans = [(self._LOG_NOISE_SQL, cutoff(self._LOG_CAP_NOISE_DAYS))]
                    continue
                break

            key = self._LOG_DEDUPE_KEY
            cursor = database.execute_sql(
                f'SELECT * FROM (SELECT t.*, row_number() OVER (PARTITION BY {key} ORDER BY created, id) AS _rn, '
                f'count(*) OVER (PARTITION BY {key}) AS _cnt FROM "trade_log" t '
                f'WHERE ({self._LOG_NOISE_SQL} OR {self._LOG_ERROR_SQL}) AND created < ?) WHERE _rn > 1 AND _rn < _cnt',
                (now.strftime("%Y-%m-%d"),))
            columns = [c[0] for c in cursor.description]
            rows = [{k: v for k, v in zip(columns, r) if k not in ("_rn", "_cnt")} for r in cursor.fetchall()]
            if rows:
                archive(rows)
                ids = [row["id"] for row in rows]
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    database.execute_sql(f'DELETE FROM "trade_log" WHERE id IN ({",".join("?" * len(chunk))})', tuple(chunk))
                deduped = len(rows)
                total -= deduped

            # Deleting frees pages inside the file but does not shrink it.
            pages = database.execute_sql("PRAGMA page_count").fetchone()[0]
            free = database.execute_sql("PRAGMA freelist_count").fetchone()[0]
            page_size = database.execute_sql("PRAGMA page_size").fetchone()[0]
            if pages and free / pages >= self._LOG_VACUUM_FREE_RATIO and free * page_size >= self._LOG_VACUUM_MIN_FREE_BYTES:
                try:
                    database.execute_sql("VACUUM")
                    vacuumed = True
                except Exception:
                    pass  # another connection is busy; the next run retries
        finally:
            raw._close_connection()
            raw._db_exit()
        return {"removed": removed, "deduped": deduped, "remaining": total, "vacuumed": vacuumed}

    def _maybe_trim_trade_logs(self):
        """At most every 6 hours per process."""
        stamp = _sys.__dict__.setdefault("_stock8_log_trim", {"ts": 0.0})
        if time.time() - stamp["ts"] < 6 * 3600:
            return None
        stamp["ts"] = time.time()
        try:
            return self._trim_trade_logs()
        except Exception as exc:
            return {"error": str(exc)[:200]}

    def _run_background_maintenance(self):
        try:
            result = {"trade_log_trim": self._maybe_trim_trade_logs()}
            return {
                "enabled": True,
                "executed": True,
                "status": "completed",
                **result,
            }
        except Exception as e:
            return {
                "enabled": True,
                "executed": False,
                "status": "error",
                "message": str(e),
            }

    def _run_ks_archive_pass(self, state):
        """One PAPER archive pass after the KS close (worker thread).

        One KIS budget per pass, in symbol queries (about 14 calls each): the
        ETF archive goes first and the universe archive gets what is left.
        The day is marked done only when both are finished."""
        engine = self.daytrade_engine
        etf_day = ""
        budget = int(getattr(engine, "_KS_ARCHIVE_PASS_SYMBOL_BUDGET", 3))
        try:
            result = engine.archive_ks_minute_bars(max_symbols=budget)
            if result.get("status") in ("saved", "done"):
                etf_day = result.get("day")
            budget -= int(result.get("attempted", 0) or 0)
        except Exception:
            budget = 0  # unknown use of the budget: leave the rest of the pass alone
        # Today's discovery universe and leaderboard (OFF -> "off", no calls).
        universe_done = False
        try:
            universe = engine.archive_ks_universe_minute_bars(max_symbols=max(0, budget))
            state["ks_universe_archive_result"] = {
                key: universe.get(key) for key in ("status", "day", "saved", "added", "failed", "remaining") if key in universe}
            universe_done = universe.get("status") in engine._KS_UNIVERSE_TERMINAL
        except Exception as exc:
            state["ks_universe_archive_result"] = {"status": "error", "message": str(exc)[:200]}
        if etf_day and universe_done:
            state["ks_archive_day"] = etf_day

    def _background_worker_loop(self, generation):
        state = self._worker_state()
        last_run_ts = 0.0
        while True:
            if generation != int(state.get("generation", 0) or 0):
                break
            # Written every pass, also while every switch is OFF or the market
            # is closed: the worker watchdog reads a stale stamp as a stall.
            state["heartbeat_ts"] = time.time()
            state["heartbeat_slow_task"] = ""
            try:
                interval = self._worker_interval_sec()
                daytrade_feature_enabled = self._daytrade_feature_enabled()
                enabled = daytrade_feature_enabled and str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true"
                exit_watch_enabled = self._kr_exit_watch_effective_enabled()
                us_enabled = self._us_auto_enabled()
                us_exit_watch_enabled = self._us_exit_watch_effective_enabled()
                auto_trade_enabled = str(self.get_config("auto_trade_enabled", "false") or "false").lower() == "true"
                loc_schedule_enabled = auto_trade_enabled and str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() == "true"
                firegate_cfg = self._firegate_sync_config()
                firegate_enabled = bool(firegate_cfg.get("enabled", False))
                firegate_interval_sec = max(30, int(firegate_cfg.get("interval_sec", 600) or 600))
                firegate_last_sync_ts = float(state.get("last_firegate_sync_ts", 0.0) or 0.0)
                now_ts = time.time()
                now_kst = _kst_now()
                # Fill history must continue after a fully sold holding disappears.
                # Keep slow gateway reads off the exit-watch thread.
                reconcile_thread = state.get("reconcile_thread")
                if (reconcile_thread is None or not reconcile_thread.is_alive()) and now_ts - float(state.get("last_reconcile_ts", 0)) >= 60:
                    state["last_reconcile_ts"] = now_ts
                    def reconcile_history():
                        try:
                            self.daytrade_engine.reconcile_order_history(max_dates=2)
                        except Exception:
                            pass
                    state["reconcile_thread"] = threading.Thread(target=self._account_worker_target(reconcile_history), daemon=True, name="stock8-fill-reconcile")
                    state["reconcile_thread"].start()
                # 11-04 per-trade verification: read-only, every 30 s, on its
                # own thread so slow KIS reads never delay exits.
                verify_thread = state.get("trade_verify_thread")
                if (verify_thread is None or not verify_thread.is_alive()) and now_ts - float(state.get("last_trade_verify_ts", 0)) >= 30:
                    state["last_trade_verify_ts"] = now_ts
                    def verify_trades():
                        try:
                            state["trade_verify_result"] = self.run_trade_verification()
                        except Exception as exc:
                            state["trade_verify_result"] = {"error": str(exc)[:200]}
                    state["trade_verify_thread"] = threading.Thread(target=self._account_worker_target(verify_trades), daemon=True, name="stock8-trade-verify")
                    state["trade_verify_thread"].start()
                # PAPER keeps the daily KS minute-bar archive (market data
                # only; LIVE would just duplicate it). Passes every 5 minutes
                # until it is saved.
                archive_thread = state.get("ks_archive_thread")
                if (PAPER_MODE and (archive_thread is None or not archive_thread.is_alive())
                        and now_kst.weekday() < 5 and now_kst.hour * 100 + now_kst.minute >= 1540
                        and state.get("ks_archive_day") != now_kst.strftime("%Y-%m-%d")
                        and now_ts - float(state.get("ks_archive_try_ts", 0) or 0) >= 300):
                    state["ks_archive_try_ts"] = now_ts
                    def archive_minutes():
                        self._run_ks_archive_pass(state)
                    state["ks_archive_thread"] = threading.Thread(target=self._account_worker_target(archive_minutes), daemon=True, name="stock8-ks-minute-archive")
                    state["ks_archive_thread"].start()
                maintenance_enabled = self._background_maintenance_enabled()
                maintenance_interval_sec = self._background_maintenance_interval_sec()
                maintenance_last_ts = float(state.get("last_background_maintenance_ts", 0.0) or 0.0)
                force_run = bool(state.get("force_run", False) or Struct._worker_force_run)
                firegate_due = firegate_enabled and (force_run or (now_ts - firegate_last_sync_ts) >= firegate_interval_sec)
                maintenance_due = maintenance_enabled and (force_run or (now_ts - maintenance_last_ts) >= maintenance_interval_sec)
                external_cycle_sync_bucket = f"{now_kst.strftime('%Y-%m-%d')}-{now_kst.hour:02d}-{now_kst.minute // 10}"
                external_cycle_sync_last_error_ts = float(state.get("last_external_cycle_sync_error_ts", 0.0) or 0.0)
                external_cycle_sync_due = (
                    _external_cycle_sync_window_open(now_kst)
                    and str(state.get("last_external_cycle_sync_bucket", "") or "") != external_cycle_sync_bucket
                    and (now_ts - external_cycle_sync_last_error_ts) >= 60
                    # US fills only arrive overnight: one verified PAPER sync a day is enough.
                    and not (PAPER_MODE and state.get("last_external_cycle_sync_verified_day") == now_kst.strftime("%Y-%m-%d"))
                )
                loc_reservation_bucket = _loc_reservation_bucket(now_kst)
                loc_reservation_retry_due = (
                    loc_schedule_enabled
                    and _loc_reservation_window_open(now_kst)
                    and str(state.get("last_loc_reservation_check_bucket", "") or "") != loc_reservation_bucket
                )
                should_run = (
                    enabled or exit_watch_enabled or us_enabled or us_exit_watch_enabled or loc_schedule_enabled
                    or firegate_enabled or external_cycle_sync_due or loc_reservation_retry_due or maintenance_due
                ) and (
                    force_run or (now_ts - last_run_ts) >= interval or firegate_due
                    or external_cycle_sync_due or loc_reservation_retry_due or maintenance_due
                )
                if should_run:
                    result = {
                        "auto_cycle": {"executed": False, "message": "국장 단타 실행 대기"} if enabled else {"executed": False, "message": "국장 단타 자동매매 비활성"},
                        "exit_watch": {"executed": False, "message": "국장 단타 자동청산 실행 대기"} if exit_watch_enabled else {"executed": False, "message": "국장 단타 자동청산 감시 비활성"},
                        "us_auto_cycle": {"executed": False, "message": "미장 단타 실행 대기"} if us_enabled else {"executed": False, "message": "미장 단타 자동매매 비활성"},
                        "us_exit_watch": {"executed": False, "message": "미장 단타 자동청산 실행 대기"} if us_exit_watch_enabled else {"executed": False, "message": "미장 단타 자동청산 감시 비활성"},
                        "loc_automation": {"executed": False, "message": "LOC 자동 예약 비활성"},
                        "firegate_sync": {"executed": False, "message": "FireGate 자동 동기화 비활성"} if firegate_enabled is False else {"executed": False, "waiting": True, "message": "FireGate 자동 동기화 대기 중", "interval_sec": firegate_interval_sec},
                        "external_cycle_sync": {"executed": False, "waiting": True, "message": "외부 체결 자동 동기화 대기 중", "scheduled_window": "08:00-10:00 KST"},
                        "maintenance": {"executed": False, "waiting": True, "message": "백그라운드 DB 최적화 대기 중", "interval_sec": maintenance_interval_sec} if maintenance_enabled else {"executed": False, "message": "백그라운드 DB 최적화 비활성"},
                    }
                    run_started_at = _kst_now().strftime("%Y-%m-%d %H:%M:%S")

                    def publish_result():
                        # Every finished stage also counts as progress.
                        state["heartbeat_ts"] = time.time()
                        # Publishing heartbeat progress must stay purely local.
                        # Reading the LOC verification store here can block on
                        # every intermediate update and previously prevented the
                        # exit watcher from starting at all.
                        verification_state = state.get("loc_reservation_verification_snapshot", {}) or {}
                        state["last_run_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
                        state["last_result"] = {
                            "interval_sec": interval,
                            "last_run_at": state["last_run_at"],
                            "daytrade_feature_enabled": daytrade_feature_enabled,
                            "daytrade_hard_locked": DAYTRADE_HARD_LOCKED,
                            "enabled": enabled,
                            "exit_watch_enabled": exit_watch_enabled,
                            "us_enabled": us_enabled,
                            "us_exit_watch_enabled": us_exit_watch_enabled,
                            "loc_schedule_enabled": loc_schedule_enabled,
                            "firegate_sync_enabled": firegate_enabled,
                            "firegate_sync_interval_sec": firegate_interval_sec,
                            "firegate_last_sync_at": _normalize_kst_timestamp(state.get("last_firegate_sync_at", "")),
                            "background_maintenance_enabled": maintenance_enabled,
                            "background_maintenance_interval_sec": maintenance_interval_sec,
                            "background_maintenance_last_at": _normalize_kst_timestamp(state.get("last_background_maintenance_at", "")),
                            "external_cycle_sync_last_at": _normalize_kst_timestamp(state.get("last_external_cycle_sync_at", "")),
                            "loc_reservation_check_last_at": _normalize_kst_timestamp(state.get("last_loc_reservation_check_at", "")),
                            "loc_reservation_verified_streak": int(verification_state.get("loc_reservation_verified_streak", 0) or 0),
                            "loc_reservation_verified_target": int(verification_state.get("loc_reservation_verified_target", self._loc_reservation_verify_target()) or self._loc_reservation_verify_target()),
                            "loc_reservation_verified_complete": bool(verification_state.get("loc_reservation_verified_complete", False)),
                            "loc_reservation_verified_version": str(verification_state.get("loc_reservation_verified_version", "") or ""),
                            "loc_reservation_verified_last_at": _normalize_kst_timestamp(verification_state.get("loc_reservation_verified_last_at", "")),
                            "loc_reservation_verified_failure_reason": str(verification_state.get("loc_reservation_verified_failure_reason", "") or ""),
                            "result": result,
                        }
                        Struct._worker_last_run_at = state["last_run_at"]
                        Struct._worker_last_result = state["last_result"]
                        self._write_worker_status_snapshot(state["last_result"])

                    # Risk exits are the heartbeat's first responsibility. Slow
                    # recommendation, history, FireGate and maintenance work is
                    # never allowed to delay an already-open position check.
                    if exit_watch_enabled:
                        result["exit_watch"] = {"executed": False, "running": True, "message": "국장 단타 자동청산 감시 중"}
                        publish_result()
                        seed = float(self.get_config("daytrade_default_seed", "5000000") or 5000000)
                        result["exit_watch"] = self.daytrade_engine.execute_exit_watch(requested_seed=seed, market="KS")
                        publish_result()

                    if us_exit_watch_enabled:
                        result["us_exit_watch"] = {"executed": False, "running": True, "message": "미장 단타 자동청산 감시 중"}
                        publish_result()
                        us_seed = float(self.get_config("daytrade_us_default_seed", self.get_config("daytrade_default_seed", "5000000")) or 5000000)
                        result["us_exit_watch"] = self.daytrade_engine.execute_exit_watch(requested_seed=us_seed, market="US")
                        publish_result()

                    # Candidate discovery/backtests are intentionally detached
                    # from exit monitoring; they can take minutes on cold data.
                    if enabled:
                        result["auto_cycle"] = self._poll_or_start_daytrade_auto(state, market="KS")
                    if us_enabled:
                        result["us_auto_cycle"] = self._poll_or_start_daytrade_auto(state, market="US")
                    publish_result()

                    if maintenance_due:
                        result["maintenance"] = {"executed": False, "running": True, "message": "주문 로그 정리 중", "interval_sec": maintenance_interval_sec}
                        publish_result()
                        # Log trim + VACUUM may run long: the watchdog allows more time.
                        state["heartbeat_slow_task"] = "maintenance"
                        result["maintenance"] = self._run_background_maintenance()
                        state["heartbeat_slow_task"] = ""
                        state["last_background_maintenance_ts"] = time.time()
                        state["last_background_maintenance_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
                        publish_result()

                    if firegate_due:
                        result["firegate_sync"] = {"executed": False, "running": True, "message": "FireGate 포트폴리오 동기화 중", "interval_sec": firegate_interval_sec}
                        publish_result()
                        state["heartbeat_slow_task"] = "firegate_sync"
                        result["firegate_sync"] = self.run_due_firegate_sync()
                        state["heartbeat_slow_task"] = ""
                        state["last_firegate_sync_ts"] = time.time()
                        state["last_firegate_sync_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
                        publish_result()

                    if loc_schedule_enabled:
                        loc_reason = "5min_reservation_verify" if loc_reservation_retry_due else "worker"
                        result["loc_automation"] = {
                            **self._poll_or_start_loc_automation(
                                state,
                                verify=loc_reservation_retry_due,
                                reason=loc_reason,
                            ),
                            "verified": bool(loc_reservation_retry_due) and not PAPER_MODE,
                            "schedule_window": _loc_reservation_window_label(now_kst),
                            "schedule_key": _loc_schedule_key(now_kst),
                            "verification_version": _LOC_RESERVATION_VERIFY_VERSION,
                        }
                        if loc_reservation_retry_due:
                            state["last_loc_reservation_check_bucket"] = loc_reservation_bucket
                            state["last_loc_reservation_check_at"] = _kst_now().strftime("%Y-%m-%d %H:%M:%S")
                    publish_result()

                    if (
                        external_cycle_sync_due
                        or state.get("external_sync_async_thread") is not None
                        or isinstance(state.get("external_sync_async_result"), dict)
                    ):
                        result["external_cycle_sync"] = self._poll_or_start_external_cycle_sync(state)
                        publish_result()
                    last_run_ts = time.time()
                    Struct._worker_force_run = False
                    state["force_run"] = False
                    publish_result()
                time.sleep(2)
            except Exception as e:
                # 12-07: this handler reads the DB and files again. When it
                # failed too (memory exhaustion), the exception left the loop
                # and the worker thread ended. Now it only logs and the loop
                # tries again on the next pass.
                try:
                    self._publish_worker_loop_error(state, e)
                except Exception as nested:
                    try:
                        state["loop_handler_error"] = f"{type(nested).__name__}"
                        print(f"Stock8 worker loop error handler failed: {type(e).__name__} / {type(nested).__name__}")
                    except Exception:
                        pass
                time.sleep(5)
        if generation == int(state.get("generation", 0) or 0):
            state["thread"] = None
        current = threading.current_thread()
        if Struct._worker_thread is current:
            Struct._worker_thread = None
            Struct._worker_started = False

    def _publish_worker_loop_error(self, state, e):
        """The worker loop's error snapshot; may raise (the loop guards it)."""
        state["last_result"] = {
            "interval_sec": self._worker_interval_sec(),
            "last_run_at": _kst_now().strftime("%Y-%m-%d %H:%M:%S"),
            "daytrade_feature_enabled": self._daytrade_feature_enabled(),
            "daytrade_hard_locked": DAYTRADE_HARD_LOCKED,
            "enabled": self._daytrade_feature_enabled() and str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true",
            "exit_watch_enabled": self._kr_exit_watch_effective_enabled(),
            "us_enabled": self._us_auto_enabled(),
            "us_exit_watch_enabled": self._us_exit_watch_effective_enabled(),
            "loc_schedule_enabled": str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() == "true",
            "firegate_sync_enabled": self._firegate_sync_config().get("enabled", False),
            "firegate_sync_interval_sec": self._firegate_sync_config().get("interval_sec", 600),
            "firegate_last_sync_at": _normalize_kst_timestamp(state.get("last_firegate_sync_at", "")),
            "external_cycle_sync_last_at": _normalize_kst_timestamp(state.get("last_external_cycle_sync_at", "")),
            "loc_reservation_check_last_at": _normalize_kst_timestamp(state.get("last_loc_reservation_check_at", "")),
            "result": {"executed": False, "message": str(e)},
        }
        state["last_run_at"] = state["last_result"].get("last_run_at", "")
        Struct._worker_last_run_at = state["last_run_at"]
        Struct._worker_last_result = state["last_result"]
        self._write_worker_status_snapshot(state["last_result"])

    # ------------------------------------------------------- worker watchdog
    def _ensure_worker_watchdog(self):
        """12-07: one daemon thread per process checks the long-running
        workers every CHECK_INTERVAL_SEC (decisions in worker_watchdog.py).
        It revives only an ended thread whose switch is ON, through the
        same start path a page request uses, and alerts on Discord.
        Returns True when it started the watchdog thread."""
        if _os.environ.get("STOCK8_BUILD_ONLY") == "1" or "build" in _sys.argv:
            return False
        if not _worker_watchdog_enabled():
            return False
        with _WATCHDOG_LOCK:
            registry = _sys.__dict__.get(_WATCHDOG_KEY)
            if not isinstance(registry, dict):
                registry = {"status": "starting", "error": "", "passes": 0, "starts": 0}
                _sys.__dict__[_WATCHDOG_KEY] = registry
            thread = registry.get("thread")
            if thread is not None and thread.is_alive():
                return False
            mod = self.model("worker_watchdog")
            dog = registry.get("dog")
            if dog is None:
                # Incidents live with the registry, so a restarted watchdog
                # does not alert the same incident again.
                dog = mod.Watchdog(notify=self._watchdog_notify,
                                   log=lambda text: print(f"Stock8 worker watchdog: {text}"))
                registry["dog"] = dog
            interval = float(mod.CHECK_INTERVAL_SEC)

            def run():
                while True:
                    time.sleep(interval)
                    try:
                        registry["heartbeat_ts"] = time.time()
                        with wiz.server.app.flask.test_request_context("/"):
                            dog.check(self._watchdog_probes(), time.time())
                        registry["passes"] = int(registry.get("passes", 0) or 0) + 1
                        registry["status"] = "running"
                        registry["error"] = ""
                    except Exception as exc:
                        try:
                            registry["status"] = "error"
                            registry["error"] = type(exc).__name__
                        except Exception:
                            pass

            thread = threading.Thread(target=run, daemon=True, name="stock8-worker-watchdog")
            registry["thread"] = thread
            registry["starts"] = int(registry.get("starts", 0) or 0) + 1
            thread.start()
            return True

    def _watchdog_probes(self):
        return self._watchdog_paper_probes() if PAPER_MODE else self._watchdog_live_probes()

    def _watchdog_notify(self, owners, text, kind="", key=""):
        """Discord alert to each owner's webhook (the one coin and trade
        verification alerts use); nothing without a webhook. Never raises."""
        prefix = "[stock8 작업 감시·모의]" if PAPER_MODE else "[stock8 작업 감시]"
        sent = False
        for owner in sorted({str(o or "").strip() for o in (owners or [])} - {""}):
            try:
                webhook = str((self.coin_alert_settings(owner) or {}).get("webhook", "") or "")
                if webhook:
                    sent = bool(self.model("notifier").shared().discord(webhook, f"{prefix} {text}")) or sent
            except Exception:
                pass
        return sent

    def _paper_worker_lanes_on(self):
        """Lanes the PAPER worker acts on for the session owner, read the same
        way _background_worker_loop reads them. Empty means everything is OFF."""
        lanes = []
        if self._daytrade_feature_enabled() and str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true":
            lanes.append("ks_entry")
        if self._kr_exit_watch_effective_enabled():
            lanes.append("ks_exit")
        if self._us_auto_enabled():
            lanes.append("us_entry")
        if self._us_exit_watch_effective_enabled():
            lanes.append("us_exit")
        auto_trade = str(self.get_config("auto_trade_enabled", "false") or "false").lower() == "true"
        if auto_trade and str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() == "true":
            lanes.append("loc")
        if self._firegate_sync_config().get("enabled", False):
            lanes.append("firegate")
        return lanes

    def _paper_watchdog_owner_ok(self, owner):
        # Same owner checks as the restart resume (_remembered_paper_worker_owner).
        if not owner or not self.orm.use("user").get(id=owner):
            return False
        return bool(wiz.model("portal/trading/paper_subscription")(wiz.server.path.root).enabled(owner))

    def _watchdog_paper_reviver(self, owner, previous):
        import flask

        def revive():
            with wiz.server.app.flask.test_request_context("/"):
                flask.session["id"] = owner
                # The page-request start path. It re-checks is_alive() under
                # the worker lock, so a running loop is never doubled.
                self._ensure_background_worker(owner=owner)
            thread = self._worker_state(owner).get("thread")
            return thread is not None and thread is not previous and thread.is_alive()
        return revive

    def _watchdog_paper_probes(self):
        import flask
        probes = []
        for key, state in list(_sys.__dict__.items()):
            if not isinstance(key, str) or not key.startswith(_PAPER_WORKER_STATE_PREFIX) or not isinstance(state, dict):
                continue
            owner = key[len(_PAPER_WORKER_STATE_PREFIX):].strip()
            if not owner:
                continue
            # Only workers that already ran in this process are watched.
            thread = state.get("thread")
            enabled = None
            try:
                with wiz.server.app.flask.test_request_context("/"):
                    flask.session["id"] = owner
                    enabled = bool(self._paper_watchdog_owner_ok(owner) and self._paper_worker_lanes_on())
            except Exception:
                enabled = None  # a failed read is not OFF: no revive, no alert
            probes.append({
                "key": "paper_worker:" + owner, "label": "모의 매매 워커(국장·미장 단타, 무한매수)",
                "owners": [owner], "enabled": enabled, "started": thread is not None,
                "alive": bool(thread is not None and thread.is_alive()),
                "heartbeat_ts": state.get("heartbeat_ts"),
                "stale_after_sec": _WATCHDOG_STALE_SEC["paper_slow_task" if state.get("heartbeat_slow_task") else "paper_worker"],
                "revive": self._watchdog_paper_reviver(owner, thread),
            })
        registry = _sys.__dict__.get(_USTH_WORKER_KEY)
        if isinstance(registry, dict) and registry.get("thread") is not None:
            thread = registry["thread"]
            enabled, owner = None, ""
            try:
                policy = self.us_trend_hold_policy_read()
                owner = str(policy.get("owner_user_id", "") or "")
                ledger = self.us_trend_hold_ledger()
                pending = any((s or {}).get("pending") for s in (ledger.get("sleeves") or {}).values())
                enabled = bool(owner and (policy.get("enabled") or pending) and self.orm.use("user").get(id=owner)
                               and self._current_user_is_admin(owner))
            except Exception:
                enabled = None
            # No restart path exists for this worker: alert only.
            probes.append({"key": "paper_us_trend_hold", "label": "모의 미장 추세보유", "owners": [owner],
                           "enabled": enabled, "started": True, "alive": thread.is_alive(),
                           "heartbeat_ts": None, "stale_after_sec": None, "revive": None})
        return probes

    def _watchdog_live_policies(self):
        """{policy row key: policy} for order policies whose owner exists."""
        rows = self.orm.use("trading_config", module="trading").rows(
            key=lambda field: field.startswith("order_policy_v1:"), dump=10000) or []
        policies = {}
        for row in rows:
            key = str(row.get("key", "") or "")
            if not key.startswith("order_policy_v1:"):
                continue
            try:
                policy = _json.loads(row.get("value", "{}"))
            except (ValueError, TypeError):
                continue
            if not isinstance(policy, dict):
                continue
            owner = str(policy.get("owner_user_id", "") or "")
            if owner and self.orm.use("user").get(id=owner):
                policies[key] = policy
        return policies

    def _watchdog_live_job_enabled(self, policy, job):
        lanes = ("infinite_buy", "daytrade_ks", "daytrade_us")
        if job == "verify":
            return any(policy.get(lane) is True for lane in lanes)
        lane = "infinite_buy" if job in ("loc", "sync") else ("daytrade_us" if job.endswith("_us") else "daytrade_ks")
        if lane != "infinite_buy" and DAYTRADE_HARD_LOCKED:
            return False
        return policy.get(lane) is True

    def _watchdog_live_probes(self):
        probes = []
        try:
            policies = self._watchdog_live_policies()
        except Exception:
            policies = None  # unknown: no revive, no alert this pass
        lanes = ("infinite_buy", "daytrade_ks", "daytrade_us")
        on_owners = sorted({str(p.get("owner_user_id")) for p in (policies or {}).values()
                            if any(p.get(lane) is True for lane in lanes)})
        registry = getattr(_sys, _LIVE_POLICY_WORKERS_KEY, None)
        if isinstance(registry, dict):
            thread = registry.get("thread")
            probes.append({
                "key": "live_dispatch", "label": "실거래 작업 분배기(단타·무한매수·검증 작업 관리)",
                "owners": on_owners, "enabled": None if policies is None else bool(on_owners),
                "started": thread is not None, "alive": bool(thread is not None and thread.is_alive()),
                "heartbeat_ts": registry.get("heartbeat_ts"), "stale_after_sec": _WATCHDOG_STALE_SEC["dispatch"],
                # The existing start path; it restarts only an ended dispatcher.
                "revive": lambda: bool(self._ensure_live_policy_workers()),
            })
            for (policy_key, job), state in list((registry.get("jobs") or {}).items()):
                job_thread = (state or {}).get("thread")
                if job_thread is None or not job_thread.is_alive():
                    continue  # the dispatcher starts an ended job again within 5 s
                policy = (policies or {}).get(policy_key)
                if policies is None:
                    enabled = None
                else:
                    enabled = bool(policy) and self._watchdog_live_job_enabled(policy, job)
                probes.append({
                    "key": f"live_job:{policy_key}:{job}", "label": _WATCHDOG_JOB_LABELS.get(job, job),
                    "owners": [str((policy or {}).get("owner_user_id", "") or "")], "enabled": enabled,
                    "started": True, "alive": True, "heartbeat_ts": state.get("heartbeat_ts"),
                    "stale_after_sec": _WATCHDOG_STALE_SEC.get(job, 1800), "revive": None,
                })
        coin = _sys.__dict__.get(_COIN_WORKER_KEY)
        coin_owner = ""
        if isinstance(coin, dict) and coin.get("thread") is not None and coin.get("status") != "locked_elsewhere":
            enabled = None
            try:
                policy = self.coin_policy_read()
                coin_owner = str(policy.get("owner_user_id", "") or "")
                enabled = bool(not COIN_HARD_LOCKED and policy.get("mode") in ("shadow", "live") and coin_owner)
            except Exception:
                enabled = None
            # No restart path (the worker holds a process file lock): alert only.
            probes.append({"key": "live_coin", "label": "코인 자동매매", "owners": [coin_owner], "enabled": enabled,
                           "started": True, "alive": coin["thread"].is_alive(),
                           "heartbeat_ts": None, "stale_after_sec": None, "revive": None})
        awake = _sys.__dict__.get("_stock8_keep_awake_thread")
        if awake is not None and hasattr(awake, "is_alive"):
            probes.append({"key": "live_keep_awake", "label": "PC 절전 방지",
                           "owners": sorted(set(on_owners) | ({coin_owner} - {""})), "enabled": True,
                           "started": True, "alive": awake.is_alive(),
                           "heartbeat_ts": None, "stale_after_sec": None, "revive": None})
        return probes

    def worker_status(self):
        self._ensure_background_worker()
        if not PAPER_MODE:
            policy = self.order_policy.status()
            registry = getattr(_sys, '_stock8_live_policy_workers', {})
            worker = registry.get('thread')
            alive = bool(worker and worker.is_alive())
            checks = [item.get('last_check', '') for item in policy.get('workers', {}).values()]
            return {'started': alive, 'alive': alive, 'interval_sec': 15,
                    'enabled': policy['daytrade_ks'], 'us_enabled': policy['daytrade_us'],
                    'exit_watch_enabled': policy['daytrade_ks'], 'us_exit_watch_enabled': policy['daytrade_us'],
                    'loc_schedule_enabled': policy['infinite_buy'],
                    'daytrade_feature_enabled': policy['daytrade'], 'daytrade_hard_locked': DAYTRADE_HARD_LOCKED,
                    'last_run_at': max(checks, default=''), 'result': policy.get('workers', {}),
                    'error': registry.get('error', '')}
        state = self._worker_state()
        verification_state = self._loc_reservation_verification_state()
        worker = state.get("thread")
        last_result = (state.get("last_result", {}) or Struct._worker_last_result).get("result", {})
        auto_cycle = last_result.get("auto_cycle", {}) if isinstance(last_result, dict) else {}
        us_auto_cycle = last_result.get("us_auto_cycle", {}) if isinstance(last_result, dict) else {}
        waiting_items = []
        for cycle in (auto_cycle, us_auto_cycle):
            if not isinstance(cycle, dict):
                continue
            for item in list(cycle.get("results", []) or [])[:6]:
                if isinstance(item, dict) and not item.get("executed"):
                    waiting_items.append(item)
        return {
            "started": bool(worker is not None and worker.is_alive()),
            "alive": worker.is_alive() if worker is not None else False,
            "daytrade_feature_enabled": self._daytrade_feature_enabled(),
            "daytrade_hard_locked": DAYTRADE_HARD_LOCKED,
            "enabled": self._daytrade_feature_enabled() and str(self.get_config("daytrade_auto_enabled", "false")).lower() == "true",
            "us_enabled": self._us_auto_enabled(),
            "exit_watch_enabled": self._kr_exit_watch_effective_enabled(),
            "us_exit_watch_enabled": self._us_exit_watch_effective_enabled(),
            "loc_schedule_enabled": str(self.get_config("auto_trade_enabled", "false") or "false").lower() == "true" and str(self.get_config("loc_auto_schedule_enabled", "true") or "true").lower() == "true",
            "firegate_sync_enabled": self._firegate_sync_config().get("enabled", False),
            "interval_sec": self._worker_interval_sec(),
            "last_run_at": _normalize_kst_timestamp(state.get("last_run_at", Struct._worker_last_run_at)),
            "firegate_last_sync_at": _normalize_kst_timestamp(state.get("last_firegate_sync_at", "")),
            "external_cycle_sync_last_at": _normalize_kst_timestamp(state.get("last_external_cycle_sync_at", "")),
            "loc_reservation_check_last_at": _normalize_kst_timestamp(state.get("last_loc_reservation_check_at", "")),
            "loc_reservation_verified_streak": int(verification_state.get("loc_reservation_verified_streak", 0) or 0),
            "loc_reservation_verified_target": int(verification_state.get("loc_reservation_verified_target", self._loc_reservation_verify_target()) or self._loc_reservation_verify_target()),
            "loc_reservation_verified_complete": bool(verification_state.get("loc_reservation_verified_complete", False)),
            "loc_reservation_verified_version": str(verification_state.get("loc_reservation_verified_version", "") or ""),
            "loc_reservation_verified_last_at": _normalize_kst_timestamp(verification_state.get("loc_reservation_verified_last_at", "")),
            "loc_reservation_verified_failure_reason": str(verification_state.get("loc_reservation_verified_failure_reason", "") or ""),
            "last_result": last_result,
            "waiting_items": waiting_items[:12],
            "auto_cycle_wait_summary": auto_cycle.get("wait_summary", {}) if isinstance(auto_cycle, dict) else {},
            "us_auto_cycle_wait_summary": us_auto_cycle.get("wait_summary", {}) if isinstance(us_auto_cycle, dict) else {},
        }

    def refresh_config_cache(self):
        """캐시 강제 갱신 (config 외부 변경 후 호출)"""
        Struct._cfg_ready = False
        self._load_config_cache()

    def _init_tables(self):
        """trading DB 테이블이 없으면 자동 생성"""
        tables = [
            "trading_config",
            "etf_watchlist",
            "trading_cycle",
            "cycle_trade",
            "trade_log",
            "account_snapshot",
            "daily_trade_summary",
            "simulation_run",
            "simulation_trade",
        ]
        for name in tables:
            try:
                db = self.orm.use(name, module="trading")
                db.orm.create_table(safe=True)
            except Exception:
                pass

    def _migrate_schema(self):
        """기존 테이블에 누락된 컬럼 자동 추가 (ALTER TABLE)"""
        migrations = [
            # trading_cycle
            ("trading_cycle", "cycle_number", "INTEGER DEFAULT 1"),
            ("trading_cycle", "t_value", "REAL DEFAULT 0.0"),
            ("trading_cycle", "total_commission", "REAL DEFAULT 0.0"),
            ("trading_cycle", "partial_sold_count", "INTEGER DEFAULT 0"),
            ("trading_cycle", "crash_buy_count", "INTEGER DEFAULT 0"),
            ("trading_cycle", "user_id", 'VARCHAR(64) DEFAULT ""'),
            # cycle_trade
            ("cycle_trade", "user_id", 'VARCHAR(64) DEFAULT ""'),
            ("cycle_trade", "commission", "REAL DEFAULT 0.0"),
            ("cycle_trade", "strategy_type", 'VARCHAR(16) DEFAULT "NORMAL"'),
            ("cycle_trade", "broker_order_no", 'VARCHAR(64) DEFAULT ""'),
            ("cycle_trade", "source", 'VARCHAR(32) DEFAULT ""'),
            # trade_log
            ("trade_log", "user_id", 'VARCHAR(64) DEFAULT ""'),
            # etf_watchlist
            ("etf_watchlist", "user_id", 'VARCHAR(64) DEFAULT ""'),
            ("etf_watchlist", "cycle_mode", 'VARCHAR(16) DEFAULT "auto"'),
            # account_snapshot
            ("account_snapshot", "user_id", 'VARCHAR(64) DEFAULT ""'),
            # daily_trade_summary
            ("daily_trade_summary", "user_id", 'VARCHAR(64) DEFAULT ""'),
            # simulation_run
            ("simulation_run", "buy_commission_rate", "REAL DEFAULT 0.0"),
            ("simulation_run", "sell_commission_rate", "REAL DEFAULT 0.0"),
            ("simulation_run", "tax_rate", "REAL DEFAULT 0.0"),
            ("simulation_run", "total_commission", "REAL DEFAULT 0.0"),
        ]
        try:
            db = self.orm.use("trading_config", module="trading")
            database = db.orm._meta.database
            for table, col, col_type in migrations:
                try:
                    database.execute_sql(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
                except Exception:
                    pass  # Column already exists
            self._drop_unique_single_column_index(database, "etf_watchlist", "symbol")
            self._drop_unique_single_column_index(database, "account_snapshot", "snapshot_date")
            self._drop_unique_single_column_index(database, "daily_trade_summary", "trade_date")
        except Exception:
            pass

    def _drop_unique_single_column_index(self, database, table, column):
        """Legacy unique indexes prevent per-user duplicate symbols/dates."""
        try:
            rows = database.execute_sql(f"SHOW INDEX FROM `{table}`").fetchall()
            by_name = {}
            for row in rows or []:
                try:
                    key_name = row[2]
                    non_unique = int(row[1])
                    column_name = str(row[4])
                except Exception:
                    continue
                by_name.setdefault(key_name, {"non_unique": non_unique, "columns": []})["columns"].append(column_name)
            for key_name, info in by_name.items():
                if key_name == "PRIMARY" or int(info.get("non_unique", 1)) != 0:
                    continue
                if info.get("columns") == [column]:
                    try:
                        database.execute_sql(f"ALTER TABLE `{table}` DROP INDEX `{key_name}`")
                    except Exception:
                        pass
            return
        except Exception:
            pass

        try:
            rows = database.execute_sql(f"PRAGMA index_list('{table}')").fetchall()
        except Exception:
            return
        for row in rows or []:
            try:
                index_name = row[1]
                is_unique = int(row[2]) == 1
            except Exception:
                continue
            if not is_unique or not index_name:
                continue
            try:
                info = database.execute_sql(f"PRAGMA index_info('{index_name}')").fetchall()
                columns = [str(item[2]) for item in (info or [])]
            except Exception:
                columns = []
            if columns == [column]:
                try:
                    database.execute_sql(f'DROP INDEX "{index_name}"')
                except Exception:
                    pass

    def db(self, name):
        """ORM Wrapper 반환 (portal/trading/model/db/{name}.py)"""
        raw = self.orm.use(name, module="trading")
        if str(name or "") in USER_SCOPED_TABLES:
            return _UserScopedDb(raw, self, str(name or ""))
        return raw

    def model(self, name):
        """portal/trading/model 하위 모델 로더."""
        return wiz.model(f"portal/trading/{name}")

    @property
    def order_policy(self):
        return wiz.model('portal/trading/order_policy')(self)

    @property
    def daytrade_broker(self):
        return self.order_policy.bind(self.kis_api, 'daytrade')

    @property
    def kis_api(self):
        """한국투자증권 API Sub-Struct"""
        if self._kis_api_obj is None:
            self._kis_api_obj = self._KisApi(self)
        return self._kis_api_obj

    # ------------------------------------------------- per-trade verification
    def _trade_verification_path(self):
        account = str(getattr(self.kis_api, 'account_no', '') or '').strip()
        if not account:
            return ''
        import hashlib
        scope = hashlib.sha256(('kis:' + account).encode()).hexdigest()[:24]
        mode = 'paper' if PAPER_MODE else 'live'
        return wiz.project.fs().abspath(f"data/{mode}/trade_verification/{scope}.json")

    def _trade_verification_notify(self, text):
        owner = str(self._current_user_id() or '')
        if not owner:
            return
        webhook = self.coin_alert_settings(owner).get('webhook', '')
        if webhook:
            prefix = '[stock8 거래검증·모의]' if PAPER_MODE else '[stock8 거래검증]'
            self.model("notifier").shared().discord(webhook, f"{prefix} {text}")

    @property
    def trade_verifier(self):
        """Per-trade verifier for the current KIS account (trade_verifier.py);
        None when no account is configured."""
        path = self._trade_verification_path()
        if not path:
            return None
        mod = self.model("trade_verifier")
        return mod.Verifier(
            path,
            broker=mod.KisReader(self.kis_api),
            local=mod.local_filled_reader(self.db("trade_log"), self.db("cycle_trade")),
            notify=self._trade_verification_notify,
        )

    def run_trade_verification(self, limit=20):
        """Read-only pass: check due orders against KIS (no order is sent)."""
        verifier = self.trade_verifier
        if verifier is None:
            return {"checked": 0, "changes": [], "message": "KIS 계좌 미설정"}
        return verifier.verify_due(limit=limit)

    @property
    def toss_api(self):
        """토스증권 API Sub-Struct"""
        if self._toss_api_obj is None:
            self._toss_api_obj = self._TossApi(self)
        return self._toss_api_obj

    @property
    def broker_provider(self):
        if PAPER_MODE:
            return "kis"
        provider = str(self.get_config("broker_provider", "kis") or "kis").strip().lower()
        if provider not in ("kis", "toss"):
            provider = "kis"
        return provider

    @property
    def broker_api(self):
        """현재 설정된 증권사 API. 무한매수 엔진은 이 속성을 통해 주문한다."""
        if self.broker_provider == "toss":
            return self.toss_api
        return self.kis_api

    @property
    def engine(self):
        """무한매수법 엔진 Sub-Struct"""
        required = ("_load_kis_api", "schedule_loc_buys", "schedule_loc_sells")
        if self._engine_obj is not None and any(hasattr(self._engine_obj, name) is False for name in required):
            self._Engine = wiz.model("portal/trading/struct/engine")
            self._engine_obj = None
        if self._engine_obj is None:
            self._engine_obj = self._Engine(self)
        return self._engine_obj

    @property
    def strategy(self):
        """고급 매도 전략 모듈"""
        return self._Strategy

    @property
    def daytrade(self):
        """국내 단타 연구/백테스트 Sub-Struct"""
        model = self._daytrade_model()
        if self._daytrade_obj is not None:
            accepts_requested_seed = self._callable_accepts_kwarg(getattr(self._daytrade_obj, "auto_train", None), "requested_seed")
            if self._daytrade_obj.__class__ is not model or accepts_requested_seed is False:
                self._daytrade_obj = None
        if self._daytrade_obj is None:
            self._daytrade_obj = model(self)
        return self._daytrade_obj

    @property
    def daytrade_engine(self):
        """국내 단타 라이브 엔진 청사진 Sub-Struct"""
        return self._daytrade_engine_model()(self)

    def _daytrade_engine_model(self):
        needs_reload = self._DaytradeEngine is None
        if needs_reload is False:
            required_attrs = ["_us_auto_buy_ready", "_us_auto_buy_window"]
            for attr in required_attrs:
                if hasattr(self._DaytradeEngine, attr) is False:
                    needs_reload = True
                    break
        if needs_reload:
            self._DaytradeEngine = wiz.model("portal/trading/struct/daytrade_engine")
            self._daytrade_engine_model_id = id(self._DaytradeEngine)
        else:
            self._daytrade_engine_model_id = id(self._DaytradeEngine)
        return self._DaytradeEngine

    def _daytrade_model(self):
        needs_reload = self._Daytrade is None
        if needs_reload is False and self._callable_accepts_kwarg(getattr(self._Daytrade, "auto_train", None), "requested_seed") is False:
            needs_reload = True
        if needs_reload:
            self._Daytrade = wiz.model("portal/trading/struct/daytrade")
        self._daytrade_model_id = id(self._Daytrade)
        return self._Daytrade

Model = Struct()
