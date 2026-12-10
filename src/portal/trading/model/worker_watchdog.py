"""Process worker watchdog (12-07): decisions only, no I/O of its own.

On 12-07 10:49 the PC ran out of memory. The PAPER server kept answering
while its trading worker thread had ended, so a held position went without
exit watch until someone opened a page. The port-based supervisor cannot see
that. struct.py runs one watchdog thread per process and hands this class a
list of probes every CHECK_INTERVAL_SEC; this class decides what to do.

A probe is a dict:
    key            unique id of the worker
    label          Korean name used in alerts
    owners         user ids whose Discord webhook gets the alert
    enabled        True / False / None. False (the switch is OFF) means no
                   revive and no alert. None (the status could not be read)
                   means no action this pass: a failed read is not OFF.
    started        False while a thread object is not there yet (starting)
    alive          thread.is_alive()
    heartbeat_ts   time.time() written by the worker every loop, or None
    stale_after_sec  heartbeat age that counts as a stall, or None
    revive         None, or the existing start path (the one page requests
                   use). Returns True when it started a new thread.

Rules:
- Revive only a thread that has ended (is_alive() is False). A thread that is
  alive but makes no progress is never doubled (a second loop could send a
  second order); that gets an alert only.
- One alert per kind per incident; one recovery alert when it is healthy again.
- Failed revives back off (REVIVE_BACKOFF_*) and stop after
  REVIVE_MAX_ATTEMPTS. A revived thread that ends before its first heartbeat
  counts as a failed revive.
"""

CHECK_INTERVAL_SEC = 60
REVIVE_MAX_ATTEMPTS = 5
REVIVE_BACKOFF_BASE_SEC = 60
REVIVE_BACKOFF_MAX_SEC = 1800

DEAD = "dead"
STALLED = "stalled"
REVIVED = "revived"
REVIVE_FAILED = "revive_failed"
GAVE_UP = "gave_up"
RECOVERED = "recovered"


def backoff_sec(failures):
    failures = max(1, int(failures or 1))
    return min(REVIVE_BACKOFF_BASE_SEC * (2 ** (failures - 1)), REVIVE_BACKOFF_MAX_SEC)


def message(kind, label, detail=""):
    detail = str(detail or "").strip()
    if kind == DEAD:
        text = f"[멈춤 감지] {label} 작업 스레드가 종료됐습니다."
        return text + (f" {detail}" if detail else "")
    if kind == STALLED:
        return (f"[진행 없음] {label} 작업이 살아 있지만 {detail} 진행 기록이 없습니다. "
                "중복 실행·중복 주문을 막기 위해 자동으로 다시 시작하지 않습니다. 서버 재시작을 검토하세요.")
    if kind == REVIVED:
        return (f"[되살림 성공] {label} 작업을 다시 시작했고 정상 진행을 확인했습니다. "
                "저장된 ON 상태와 미체결·검증 보류 규칙을 그대로 따릅니다.")
    if kind == REVIVE_FAILED:
        return f"[되살림 실패] {label} 작업을 다시 시작하지 못했습니다 ({detail}). 간격을 늘려 다시 시도합니다."
    if kind == GAVE_UP:
        return (f"[되살림 중단] {label} 작업 재시작이 {detail}회 연속 실패해 자동 재시도를 멈췄습니다. "
                "서버 재시작이나 화면 확인이 필요합니다.")
    if kind == RECOVERED:
        return f"[회복] {label} 작업이 다시 정상 진행 중입니다."
    return f"[{kind}] {label} {detail}".strip()


class Watchdog:
    def __init__(self, notify=None, log=None):
        self.notify = notify or (lambda owners, text, kind, key: None)
        self.log = log or (lambda text: None)
        self.incidents = {}
        self.events = []

    # ------------------------------------------------------------ helpers
    def _emit(self, probe, kind, detail=""):
        text = message(kind, probe.get("label") or probe.get("key"), detail)
        self.events.append({"key": probe.get("key"), "kind": kind, "text": text})
        del self.events[:-50]
        try:
            self.log(text)
        except Exception:
            pass
        try:
            self.notify(list(probe.get("owners") or []), text, kind, probe.get("key"))
        except Exception:
            pass  # an alert never stops the watchdog

    def _fail(self, probe, inc, now, reason):
        inc["failures"] += 1
        inc["next_try"] = now + backoff_sec(inc["failures"])
        if inc["failures"] >= REVIVE_MAX_ATTEMPTS:
            inc["gave_up"] = True
            self._emit(probe, GAVE_UP, str(inc["failures"]))
        elif inc["failures"] == 1:
            self._emit(probe, REVIVE_FAILED, reason)

    # ------------------------------------------------------------ public
    def check(self, probes, now):
        for probe in probes or []:
            try:
                self.observe(probe, now)
            except Exception as exc:  # one bad probe never hides the others
                try:
                    self.log(f"watchdog probe {probe.get('key')} failed: {type(exc).__name__}")
                except Exception:
                    pass
        return list(self.events)

    def observe(self, probe, now):
        key = probe["key"]
        inc = self.incidents.get(key)
        enabled = probe.get("enabled")
        if enabled is None:
            return None  # unknown status: neither revive nor alert
        if enabled is False:
            # OFF is a no-op: forget the incident without an alert or revive.
            self.incidents.pop(key, None)
            return None
        if probe.get("started", True) is False:
            return None
        alive = bool(probe.get("alive"))
        hb = probe.get("heartbeat_ts")
        stale_after = probe.get("stale_after_sec")
        stalled = bool(alive and stale_after and hb is not None and now - float(hb) > float(stale_after))

        if alive and inc and inc.get("revived_at"):
            # Our own revive: success needs a heartbeat newer than the revive.
            if hb is None or not stale_after:
                self._emit(probe, REVIVED)
                self.incidents.pop(key, None)
                return REVIVED
            if float(hb) >= inc["revived_at"]:
                if not stalled:
                    self._emit(probe, REVIVED)
                    self.incidents.pop(key, None)
                    return REVIVED
            elif now - inc["revived_at"] <= float(stale_after):
                return None  # started, first pass still running
            stalled = True

        if alive and not stalled:
            if inc:
                self._emit(probe, RECOVERED)
                self.incidents.pop(key, None)
                return RECOVERED
            return None

        if alive and stalled:
            if inc is None or inc.get("kind") != STALLED:
                last = max(float(hb if hb is not None else 0.0), float((inc or {}).get("revived_at") or 0.0))
                age = now - (last or now)
                self.incidents[key] = {"kind": STALLED, "since": now, "failures": 0, "next_try": 0.0,
                                       "revived_at": 0.0, "gave_up": False}
                self._emit(probe, STALLED, f"{max(1, int(age // 60))}분째")
                return STALLED
            return None

        # The thread has ended.
        revive = probe.get("revive")
        if inc is None or inc.get("kind") != DEAD:
            inc = {"kind": DEAD, "since": now, "failures": 0, "next_try": 0.0, "revived_at": 0.0, "gave_up": False}
            self.incidents[key] = inc
            self._emit(probe, DEAD, "자동으로 다시 시작합니다." if revive else
                       "자동 재시작 경로가 없어 서버 재시작이 필요합니다.")
        if revive is None or inc["gave_up"]:
            return DEAD
        if inc["revived_at"]:
            # The thread we started ended before its first heartbeat.
            inc["revived_at"] = 0.0
            self._fail(probe, inc, now, "다시 시작한 스레드가 곧바로 종료됨")
            if inc["gave_up"]:
                return GAVE_UP
        if now < inc["next_try"]:
            return DEAD
        try:
            started = bool(revive())
            reason = "" if started else "시작 경로가 스레드를 띄우지 않음"
        except Exception as exc:
            started, reason = False, type(exc).__name__
        if started:
            inc["revived_at"] = now
            return "reviving"
        self._fail(probe, inc, now, reason)
        return GAVE_UP if inc["gave_up"] else REVIVE_FAILED


class WorkerWatchdogModel:
    Watchdog = Watchdog
    message = staticmethod(message)
    backoff_sec = staticmethod(backoff_sec)
    CHECK_INTERVAL_SEC = CHECK_INTERVAL_SEC
    REVIVE_MAX_ATTEMPTS = REVIVE_MAX_ATTEMPTS


Model = WorkerWatchdogModel
