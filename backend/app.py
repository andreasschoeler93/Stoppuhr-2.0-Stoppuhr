# ----------------------------------------
# Stoppuhr Webserver
# Version: v0.47.1
# Status: stable-beta
# ----------------------------------------


import csv
import io
import json
import logging
import math
import os
import re
import socket
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Any, Final, Iterator, Optional

import archive
import auth
import battery_calibration
import charger_firmware
import device_logs
import finish as finish_module
import firmware_store
import ladekoffer
import limits as limits_module
import longterm_vitals
import node_info
import node_names
import pi_update
import psutil
import redis
import state_store
from state_models import PressEvent, Startcard as Startcard, State, Taster, UnresolvedFinish, Vital
from state_store import (
    DEMO_DATA_KEYS as DEMO_DATA_KEYS,
    MODE_DEMO,
    MODE_OFFICIAL,
    STATE_KEY as STATE_KEY,
)
import vitals_history
import wifi_config
from flask import (
    Flask,
    Response,
    abort,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
)
from flask.sessions import SecureCookieSessionInterface
from flask.typing import ResponseReturnValue
from xml_writer import create_xml_heats


APP_VERSION: Final[str] = "0.47.4"
DEFAULT_PORT: Final[int] = 1999  # Since JAuswertung expected this port
EXIT_ERROR: Final[int] = 1
STARTER_KEY: Final[str] = "starter"
FINISH_KEY: Final[str] = finish_module.FINISH_KEY
INFO_KEY: Final[str] = "info"
STARTER_STOP_MIN_MS: Final[int] = 1500  # Zweiter Starter-Druck davor gilt als Prellen
STARTER_FINISH_GRACE_MS: Final[int] = 5000  # Kombirolle: so lange nach Lauf-Ende zaehlt ein Druck noch als Zieleinlauf
TASTER_CLOCK_SYNC_MAX_AGE_MS: Final[int] = 60_000
KEEP_HOURS_DEFAULT: Final[float] = 6.0
MANUAL_WAKE_TIMEOUT_MS: Final[int] = 60_000
ALL_WAKE_TIMEOUT_MS: Final[int] = 360_000
HEATS_XML_PATH: Final[str] = os.environ.get("HEATS_XML_PATH", "/app/results/heats.xml")


app = Flask(__name__, static_folder="static", template_folder="templates")
app.json.ensure_ascii = False
redis_store = redis.Redis(
    host=os.environ.get("REDIS_HOST", "redis"),
    port=int(os.environ.get("REDIS_PORT", "6379")),
    db=0,
    decode_responses=True,
    socket_connect_timeout=1.0,
    socket_timeout=1.0,
)
_STATE_CHANGE_CONDITION = threading.Condition()
_STATE_CHANGE_INSTANCE = uuid.uuid4().hex
_STATE_CHANGE_ID = 0
DISPLAY_LONG_POLL_MAX_MS: Final[int] = 1500
logger = app.logger


class _MemoryLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self._records: deque[str] = deque(maxlen=500)
        self._lock = threading.Lock()
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            with self._lock:
                self._records.append(line)
        except Exception:
            self.handleError(record)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._records)


_pi_log_handler = _MemoryLogHandler()
logger.setLevel(logging.INFO)
logger.addHandler(_pi_log_handler)


TASTER_LETTERS = "ABCDEFGHIJKL"


def _default_state() -> State:
    return state_store.default_state()


def _new_demo_data(st: State) -> dict[str, Any]:
    return state_store.new_demo_data(st)


def _demo_state_view(root: State) -> State:
    return state_store.demo_state_view(root, save_state)


def _active_state(root: State) -> State:
    return state_store.active_state(root, save_state)


def _first_available_run(st: State) -> int:
    return state_store.first_available_run(st)


@contextmanager
def _measure_lock_part(name: str) -> Iterator[None]:
    if not has_request_context() or not g.get("state_locked", False):
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        parts = g.setdefault("state_lock_parts", {})
        parts[name] = parts.get(name, 0.0) + (time.monotonic() - started) * 1000


def load_state() -> State:
    with _measure_lock_part("zustand_laden"):
        return state_store.load_state(redis_store, save_state)


def save_state(state: State) -> None:
    with _measure_lock_part("zustand_speichern"):
        state_store.save_state(redis_store, state, _notify_state_change)


def _state_change_token() -> str:
    with _STATE_CHANGE_CONDITION:
        return f"{_STATE_CHANGE_INSTANCE}-{_STATE_CHANGE_ID}"


def _notify_state_change() -> None:
    global _STATE_CHANGE_ID
    with _STATE_CHANGE_CONDITION:
        _STATE_CHANGE_ID += 1
        _STATE_CHANGE_CONDITION.notify_all()


def _wait_for_state_change(since: str, timeout_ms: int) -> None:
    deadline = time.monotonic() + timeout_ms / 1000
    with _STATE_CHANGE_CONDITION:
        while f"{_STATE_CHANGE_INSTANCE}-{_STATE_CHANGE_ID}" == since:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            _STATE_CHANGE_CONDITION.wait(remaining)


def now_ms() -> int:
    return int(time.time() * 1000)


def _auto_next_delay_ms(st: State) -> int:
    """Wartezeit bis zum automatischen Wechsel in den naechsten Lauf (Einstellung, Standard 10 s)."""
    try:
        return max(0, int(st.get("settings", {}).get("auto_next_run_s", 10))) * 1000
    except (TypeError, ValueError):
        return 10_000


def _mode_taster_status(st: State, now: int) -> list[dict[str, Any]]:
    acknowledgements = st.get("mode_acknowledgements") or {}
    vitals = st.get("vitals") or {}
    session_id = st.get("mode_session_id")
    notice_id = st.get("release_notice_id")
    devices = []
    for taster in st.get("tasters") or []:
        mac = str(taster.get("mac") or "")
        vital = vitals.get(mac) or {}
        ack = acknowledgements.get(mac) or {}
        last_seen = int(vital.get("ts") or 0)
        devices.append({
            "mac": mac,
            "letter": taster.get("letter"),
            "name": taster.get("name"),
            "fw": vital.get("fw") or taster.get("fw"),
            "mode_supported": int(taster.get("mode_protocol") or 0) >= 1,
            "online": bool(last_seen and now - last_seen <= TASTER_ONLINE_TIMEOUT_MS),
            "acknowledged": bool(
                session_id
                and notice_id
                and ack.get("mode_session_id") == session_id
                and ack.get("release_notice_id") == notice_id
            ),
            "acknowledged_ts": ack.get("ts"),
        })
    return devices


def _is_range_test_taster(st: State, mac: str) -> bool:
    """True, wenn der Funktest laeuft und dieser Taster der gewaehlte Buchstabe ist."""
    settings = st.get("settings", {})
    letter = str(settings.get("range_test_letter") or "").strip().upper()
    if not letter or str(settings.get("range_test_on", "0")) != "1":
        return False
    return any(t.get("mac") == mac and str(t.get("letter") or "").upper() == letter for t in st.get("tasters", []))


DEFAULT_WAKE_PINS: Final[str] = "8,9,10,11,12,13,14,15,0,1"
DEFAULT_WAKE_ORDER: Final[str] = "1,2,3,4,5,6,7,8,9,10"


def _parse_wake_pins(value: Any) -> Optional[list[int]]:
    """MCP-Pins (0..15) der Magnet-Trigger fuer Slot 1..10; None bei ungueltiger Eingabe."""
    try:
        pins = [int(p) for p in str(value).replace(";", ",").replace(" ", ",").split(",") if p.strip()]
    except ValueError:
        return None
    if len(pins) != 10 or any(not 0 <= p <= 15 for p in pins):
        return None
    return pins


def _parse_wake_order(value: Any) -> Optional[list[int]]:
    """Slotnummern in Weckreihenfolge; jede Slotnummer 1..10 muss genau einmal vorkommen."""
    try:
        order = [int(p) for p in str(value).replace(";", ",").replace(" ", ",").split(",") if p.strip()]
    except ValueError:
        return None
    if len(order) != 10 or sorted(order) != list(range(1, 11)):
        return None
    return order


def _wake_config(st: State) -> dict[str, Any]:
    """Wecksequenz des Ladekoffers; wird dem Koffer in der Antwort auf POST /api/charger mitgegeben."""
    pins = _parse_wake_pins(st.get("settings", {}).get("charger_wake_pins", DEFAULT_WAKE_PINS))
    order = _parse_wake_order(st.get("settings", {}).get("charger_wake_order", DEFAULT_WAKE_ORDER))
    return {
        "pins": pins or _parse_wake_pins(DEFAULT_WAKE_PINS),
        "order": order or _parse_wake_order(DEFAULT_WAKE_ORDER),
        "ms": _int_setting(st, "charger_wake_ms", 3000),
        "gap_ms": _int_setting(st, "charger_wake_gap_ms", 1000),
    }


def _record_manual_wake_result(st: State, result: dict[str, Any]) -> None:
    results = st.setdefault("charger_manual_wake_results", [])
    results.append(result)
    del results[:-20]


def _int_setting(st: State, key: str, default: int) -> int:
    try:
        return int(st.get("settings", {}).get(key, default))
    except (TypeError, ValueError):
        return default


START_DEVIATION_WINDOW_MS = 3000  # Bahntaster-Druck bis so lange vor dem Start zaehlt als Startabweichung


def _stop_lockout_ms(st: State) -> int:
    """Stopp-Sperre nach dem Start in ms (Einstellung, Standard 5 s, 0 = aus)."""
    try:
        return max(0, int(st.get("settings", {}).get("stop_lockout_s", 5))) * 1000
    except (TypeError, ValueError):
        return 5_000


def _advance_run(st: State) -> None:
    if st.get("_demo_root") is not None:
        current_run = int(st.get("current_run") or 0)
        startcards = st.get("startcards") or {}
        if startcards.get("synthetic"):
            next_run = current_run + 1
            lanes = state_store.demo_assigned_lanes(st)
            cards = state_store.demo_startcards_for_run(next_run, lanes)
            st.setdefault("startcards_per_run", {})[str(next_run)] = cards
            rows = startcards.setdefault("rows", [])
            rows.extend(cards)
            startcards["row_count"] = len(rows)
            startcards["max_lane"] = max(lanes, default=0)
            startcards["synthetic_lanes"] = lanes
            runs = {
                int(run) for run in startcards.get("runs", [])
                if str(run).isdigit()
            }
            runs.add(next_run)
            startcards["runs"] = sorted(runs)
            st["current_run"] = next_run
        else:
            available_runs = sorted(
                int(run) for run, cards in (st.get("startcards_per_run") or {}).items()
                if str(run).isdigit() and cards
            )
            if available_runs:
                later_runs = [run for run in available_runs if run > current_run]
                st["current_run"] = later_runs[0] if later_runs else available_runs[0]
            else:
                st["current_run"] = current_run + 1
        st["demo_round"] = int(st.get("demo_round") or 1) + 1
    else:
        st["current_run"] = int(st.get("current_run") or 0) + 1
    st["current_attempt"] = 1
    st["run_finished_ts"] = None
    save_state(st)


def _maybe_advance_run(st: State) -> bool:
    """Springt in den naechsten Lauf, wenn der abgeschlossene Lauf lange genug angezeigt wurde."""
    finished = st.get("run_finished_ts")
    if finished is not None and now_ms() - int(finished) >= _auto_next_delay_ms(st):
        method = request.method if has_request_context() else "internal"
        path = request.path if has_request_context() else "run-advance"
        wait_started = time.monotonic()
        if not _STATE_LOCK.acquire(timeout=_STATE_LOCK_TIMEOUT_S):
            waited_ms = (time.monotonic() - wait_started) * 1000
            with _STATE_LOCK_OWNER_LOCK:
                owner = dict(_STATE_LOCK_OWNER) if _STATE_LOCK_OWNER else None
            owner_description = "unbekannt"
            if owner:
                owner_age_ms = (time.monotonic() - owner["started"]) * 1000
                owner_description = (
                    f"{owner['method']} {owner['path']} seit {owner_age_ms:.0f} ms"
                )
            logger.warning(
                "Laufwechsel wegen belegter Zustandssperre zurueckgestellt: %s %s "
                "(Wartezeit %.0f ms; gehalten von %s)",
                method, path, waited_ms, owner_description,
            )
            return False

        owner_tracked = False
        lock_started = time.monotonic()
        try:
            owner_tracked = _record_state_lock_owner(method, path, lock_started)
            fresh_root = load_state()
            fresh = (
                _demo_state_view(fresh_root)
                if st.get("_demo_root") is not None
                else fresh_root
            )
            fresh_finished = fresh.get("run_finished_ts")
            if (fresh_finished is not None
                    and now_ms() - int(fresh_finished) >= _auto_next_delay_ms(fresh)):
                _advance_run(fresh)
            st.clear()
            st.update(fresh)
        finally:
            held_ms = (time.monotonic() - lock_started) * 1000
            if owner_tracked:
                _clear_state_lock_owner()
            _STATE_LOCK.release()
            if held_ms >= 250:
                logger.warning(
                    "Lang gehaltene Zustandssperre: %s %s (Wartezeit %.0f ms; gehalten %.0f ms)",
                    method, path, (lock_started - wait_started) * 1000, held_ms,
                )
    return True


def _parse_attempt_key(key: str) -> Optional[tuple[int, int]]:
    try:
        run_s, separator, attempt_s = str(key).partition("/")
        run = int(run_s)
        attempt = int(attempt_s) if separator else 1
    except ValueError:
        return None
    if run < 1 or attempt < 1:
        return None
    return run, attempt


def _attempt_key(run: int, attempt: int) -> str:
    return str(run) if attempt == 1 else f"{run}/{attempt}"


def _adopted_versions(st: State, run_key: str) -> list[dict[str, Any]]:
    """Uebertragene Zieleinlauf-Versionen eines Versuchs (alter Stand v0.13.2: einzelnes Dict)."""
    value = (st.get("finish_adopted") or {}).get(run_key)
    if isinstance(value, dict):
        return [value]
    return list(value or [])


def _next_attempt(st: State, run: int) -> int:
    attempts = [
        attempt
        for key in (st.get("triggers_per_run") or {})
        if (parsed := _parse_attempt_key(key)) is not None
        for existing_run, attempt in [parsed]
        if existing_run == run
    ]
    # Unterversionen aus uebernommenen Zieleinlauf-Zeiten sind ebenfalls vergeben
    for key in (st.get("finish_adopted") or {}):
        parsed = _parse_attempt_key(key)
        if parsed is not None and parsed[0] == run:
            attempts.extend(int(entry["attempt"]) for entry in _adopted_versions(st, key))
    return max(attempts, default=0) + 1


def _prepare_attempt(st: State, run: int) -> int:
    old_run = int(st.get("current_run") or 0)
    old_attempt = int(st.get("current_attempt") or 1)
    old_key = _attempt_key(old_run, old_attempt) if old_run else ""
    old_presses = (st.get("triggers_per_run") or {}).get(old_key) or {}
    if st.get("run_finished_ts") is None and old_presses.get(STARTER_KEY):
        aborted = set(st.get("aborted_attempts") or [])
        aborted.add(old_key)
        st["aborted_attempts"] = sorted(aborted)

    current_key = _attempt_key(run, old_attempt)
    existing_attempt = (st.get("triggers_per_run") or {}).get(current_key)
    if old_run == run and not existing_attempt:
        attempt = old_attempt
    else:
        attempt = _next_attempt(st, run)
    st["current_run"] = run
    st["current_attempt"] = attempt
    st["run_finished_ts"] = None
    st["start_locked_until_ms"] = now_ms() + _stop_lockout_ms(st)
    return attempt


# ----------------------------------------
# Anmeldung (Weboberflaeche). Die Schnittstellen der Taster und der Export fuer JAuswertung
# bleiben offen, sonst koennten sich die Taster nicht mehr melden.
# ----------------------------------------
_OPEN_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset({
    ("GET", "/login"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/setup"),
    ("POST", "/api/auth/logout"),
    ("GET", "/api/version"),
    ("POST", "/api/taster"),
    ("POST", "/api/vitals"),
    ("POST", "/api/charger"),
    ("GET", "/api/charger/firmware"),
    ("POST", "/api/triggers"),
    ("GET", "/api/display"),
    ("POST", "/api/display/acknowledge"),
    ("POST", "/api/mode/ack"),
    ("POST", "/api/taster/preselect"),
    ("POST", "/api/abort-run"),
    ("POST", "/api/abort-press"),
    ("GET", "/api/firmware/download"),
    ("POST", "/api/ota-status"),
    ("GET", "/heats.xml"),
    ("GET", "/legacy/heats.xml"),
})
LOGIN_MAX_FAILS: Final[int] = 5
LOGIN_WINDOW_S: Final[int] = 60
_login_fails: dict[str, list[float]] = defaultdict(list)


def _auth_active() -> bool:
    return not app.config.get("AUTH_DISABLED")


@app.before_request
def _require_login() -> Optional[ResponseReturnValue]:
    if not _auth_active():
        return None
    method = "GET" if request.method == "HEAD" else request.method
    path = request.path
    if path.startswith("/static/"):
        return None
    is_open = (method, path) in _OPEN_ROUTES
    if is_open:
        return None
    try:
        cred = auth.load(redis_store)
    except redis.RedisError:
        return jsonify({"ok": False, "error": "Redis nicht erreichbar"}), 503
    if cred and session.get("u") == cred["user"] and session.get("f") == auth.fingerprint(cred):
        return None
    if path.startswith("/api/"):
        return jsonify({"ok": False, "error": "auth", "setup": cred is None}), 401
    return redirect("/login")


# Der Zustand wird als Ganzes geladen, geaendert und gespeichert. Ohne Sperre ueberschreiben sich
# gleichzeitige Anfragen (z. B. zwei Taster, die zugleich druecken) gegenseitig und ein Druck geht verloren.
# Deshalb laufen alle API-Anfragen nacheinander; nur langsame Routen ohne Zustandsaenderung sind ausgenommen.
_STATE_LOCK: Final = threading.RLock()
_STATE_LOCK_TIMEOUT_S: Final[float] = 0.25
_STATE_LOCK_OWNER_LOCK: Final = threading.Lock()
_STATE_LOCK_OWNER: Optional[dict[str, Any]] = None
_ALERT_STATE_LOCK: Final = threading.Lock()
_PI_ALERT_STATUS_LOCK: Final = threading.Lock()
_PI_ALERT_STATUS: dict[str, Any] = {"ts": 0, "nodes": []}
_VITAL_LOCKS: Final = tuple(threading.Lock() for _ in range(256))
_CHARGER_LOCK: Final = threading.Lock()
_TELEMETRY_LOCK_TIMEOUT_S: Final[float] = 1.0
_UNLOCKED_PREFIXES: Final[tuple[str, ...]] = (
    "/api/startcards/reload", "/api/pi-update", "/api/cluster", "/api/system-status", "/api/wifi-config", "/api/node-names",
    "/api/firmware/releases", "/api/firmware/deploy", "/api/firmware/download",
    "/api/charger/firmware", "/api/charger-firmware", "/api/vitals/pi", "/api/vitals/history",
    "/api/archive", "/api/alert-state",
)


def _record_state_lock_owner(method: str, path: str, started: float) -> bool:
    global _STATE_LOCK_OWNER
    thread_id = threading.get_ident()
    with _STATE_LOCK_OWNER_LOCK:
        if _STATE_LOCK_OWNER and _STATE_LOCK_OWNER["thread_id"] == thread_id:
            return False
        _STATE_LOCK_OWNER = {
            "method": method,
            "path": path,
            "started": started,
            "thread_id": thread_id,
        }
    return True


def _clear_state_lock_owner() -> None:
    global _STATE_LOCK_OWNER
    with _STATE_LOCK_OWNER_LOCK:
        if _STATE_LOCK_OWNER and _STATE_LOCK_OWNER["thread_id"] == threading.get_ident():
            _STATE_LOCK_OWNER = None


def _telemetry_locks_enter() -> Optional[ResponseReturnValue]:
    if request.method != "POST":
        return None
    locks: tuple[threading.Lock, ...] = ()
    if request.path == "/api/vitals":
        payload = request.get_json(force=True, silent=True)
        mac = payload.get("mac") if isinstance(payload, dict) else None
        key = mac.upper() if isinstance(mac, str) else ""
        locks = (_VITAL_LOCKS[hash(key) % len(_VITAL_LOCKS)],)
    elif request.path == "/api/charger":
        locks = (_CHARGER_LOCK,)
    elif request.path == "/api/competition/end":
        locks = (*_VITAL_LOCKS, _CHARGER_LOCK)
    if not locks:
        return None
    acquired: list[threading.Lock] = []
    g.telemetry_locks = acquired
    deadline = time.monotonic() + _TELEMETRY_LOCK_TIMEOUT_S
    for lock in locks:
        if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            logger.warning("API-Anfrage wegen laufender Diagnoseverarbeitung abgelehnt: %s %s",
                           request.method, request.path)
            response = jsonify({
                "ok": False,
                "error": "state_busy",
                "message": "Die Diagnoseverarbeitung ist gerade belegt. Bitte erneut versuchen.",
            })
            response.headers["Retry-After"] = "1"
            return response, 503
        acquired.append(lock)
    return None


@app.before_request
def _state_lock_enter() -> Optional[ResponseReturnValue]:
    path = request.path
    # Reine Lese-Abfragen (Browser, Taster-Displays) blockieren nicht; sie schreiben den Zustand nicht
    if request.method in ("GET", "HEAD") and path != "/api/network-status":
        return
    telemetry_error = _telemetry_locks_enter()
    if telemetry_error is not None:
        return telemetry_error
    if path == "/api/charger" and request.method == "POST":
        return None
    if path.startswith("/api/") and not path.startswith(_UNLOCKED_PREFIXES):
        return _acquire_state_lock()


def _acquire_state_lock() -> Optional[ResponseReturnValue]:
    path = request.path
    wait_started = time.monotonic()
    if not _STATE_LOCK.acquire(timeout=_STATE_LOCK_TIMEOUT_S):
        waited_ms = (time.monotonic() - wait_started) * 1000
        with _STATE_LOCK_OWNER_LOCK:
            owner = dict(_STATE_LOCK_OWNER) if _STATE_LOCK_OWNER else None
        owner_description = "unbekannt"
        if owner:
            owner_age_ms = (time.monotonic() - owner["started"]) * 1000
            owner_description = (
                f"{owner['method']} {owner['path']} seit {owner_age_ms:.0f} ms"
            )
        logger.warning(
            "API-Anfrage wegen belegter Zustandssperre abgelehnt: %s %s "
            "(Wartezeit %.0f ms; gehalten von %s)",
            request.method, path, waited_ms, owner_description,
        )
        response = jsonify({
            "ok": False,
            "error": "state_busy",
            "message": "Der Wettkampfzustand ist gerade belegt. Bitte erneut versuchen.",
        })
        response.headers["Retry-After"] = "1"
        return response, 503
    g.state_locked = True
    g.state_lock_started = time.monotonic()
    g.state_lock_wait_ms = (g.state_lock_started - wait_started) * 1000
    g.state_lock_owner_tracked = _record_state_lock_owner(
        request.method, path, g.state_lock_started
    )
    return None


def _release_state_lock() -> None:
    if g.pop("state_locked", False):
        held_ms = (time.monotonic() - g.pop("state_lock_started")) * 1000
        wait_ms = g.pop("state_lock_wait_ms")
        if g.pop("state_lock_owner_tracked", False):
            _clear_state_lock_owner()
        _STATE_LOCK.release()
        if held_ms >= 250:
            parts = g.pop("state_lock_parts", {})
            details = ", ".join(f"{name}={elapsed:.0f} ms" for name, elapsed in parts.items())
            logger.warning(
                "Lang gehaltene Zustandssperre: %s %s (Wartezeit %.0f ms; gehalten %.0f ms; %s)",
                request.method, request.path, wait_ms, held_ms, details or "keine Einzelschritte",
            )
        else:
            g.pop("state_lock_parts", None)


@app.teardown_request
def _state_lock_exit(_exc: Optional[BaseException]) -> None:
    _release_state_lock()
    for lock in reversed(g.pop("telemetry_locks", [])):
        lock.release()


@contextmanager
def _measure_step(steps: dict[str, float], name: str) -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    finally:
        steps[name] = (time.monotonic() - started) * 1000


def _log_slow_telemetry(steps: dict[str, float]) -> None:
    if sum(steps.values()) >= 250:
        details = ", ".join(f"{name}={elapsed:.0f} ms" for name, elapsed in steps.items())
        logger.warning("Langsame Statusverarbeitung %s: %s", request.path, details)


class _RedisKeySessions(SecureCookieSessionInterface):
    """Sitzungs-Cookies mit dem Schluessel aus Redis (beide Pis teilen ihn)."""

    def get_signing_serializer(self, app: Flask):
        if not app.secret_key:
            try:
                app.secret_key = auth.secret(redis_store)
            except redis.RedisError:
                return None
        return super().get_signing_serializer(app)


app.session_interface = _RedisKeySessions()


def _login_session(cred: dict[str, str]) -> None:
    session.clear()
    session.permanent = True
    session["u"] = cred["user"]
    session["f"] = auth.fingerprint(cred)


app.permanent_session_lifetime = 30 * 24 * 3600
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)


@app.get("/login")
def login_page() -> str:
    try:
        setup = auth.load(redis_store) is None
    except redis.RedisError:
        setup = False
    return render_template("login.html", version=APP_VERSION, setup=setup)


@app.post("/api/auth/login")
def api_auth_login() -> ResponseReturnValue:
    body = request.get_json(silent=True) or {}
    ip = request.remote_addr or "?"
    recent = [t for t in _login_fails[ip] if time.time() - t < LOGIN_WINDOW_S]
    _login_fails[ip] = recent
    if len(recent) >= LOGIN_MAX_FAILS:
        return jsonify({"ok": False, "error": "Zu viele Versuche, bitte eine Minute warten"}), 429
    user, password = str(body.get("user", "")), str(body.get("password", ""))
    if not auth.verify(redis_store, user, password):
        _login_fails[ip].append(time.time())
        return jsonify({"ok": False, "error": "Benutzer oder Kennwort falsch"}), 401
    _login_fails.pop(ip, None)
    _login_session(auth.load(redis_store))
    return jsonify({"ok": True})


@app.post("/api/auth/setup")
def api_auth_setup() -> ResponseReturnValue:
    """Erster Zugang: nur moeglich, solange noch keiner festgelegt ist."""
    body = request.get_json(silent=True) or {}
    user, password = str(body.get("user", "")), str(body.get("password", ""))
    problem = auth.validate(user, password)
    if problem:
        return jsonify({"ok": False, "error": problem}), 400
    try:
        created = auth.create_first(redis_store, user, password)
    except redis.ReadOnlyError:
        return jsonify({"ok": False, "error": "Dieser Pi ist gerade nur Kopie (Redis schreibgeschÃ¼tzt)"}), 503
    if not created:
        return jsonify({"ok": False, "error": "Es gibt bereits einen Zugang"}), 409
    _login_session(auth.load(redis_store))
    return jsonify({"ok": True})


@app.post("/api/auth/logout")
def api_auth_logout() -> ResponseReturnValue:
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/auth/status")
def api_auth_status() -> ResponseReturnValue:
    return jsonify({"ok": True, "user": session.get("u")})


@app.post("/api/auth/change")
def api_auth_change() -> ResponseReturnValue:
    body = request.get_json(silent=True) or {}
    cred = auth.load(redis_store) or {}
    if not auth.verify(redis_store, str(cred.get("user", "")), str(body.get("current", ""))):
        return jsonify({"ok": False, "error": "Aktuelles Kennwort falsch"}), 403
    user, password = str(body.get("user", "")), str(body.get("password", ""))
    problem = auth.validate(user, password)
    if problem:
        return jsonify({"ok": False, "error": problem}), 400
    auth.replace(redis_store, user, password)
    _login_session(auth.load(redis_store))
    return jsonify({"ok": True})

@app.get("/")
def index() -> str:
    # Bad-Pi färbt die Oberfläche anders ein; nur bekannte Rollen zulassen
    node_kind = os.environ.get("ROLLE", "")
    if node_kind not in ("koffer", "bad"):
        node_kind = ""
    return render_template("index.html", version=APP_VERSION, node_kind=node_kind)


@app.get("/simulator")
def simulator() -> str:
    return render_template("simulator.html", version=APP_VERSION)


@app.get("/api/version")
def api_version() -> dict[str, str]:
    return {"version": str(APP_VERSION), "status": "stable-beta"}


@app.get("/api/settings")
def api_get_settings() -> ResponseReturnValue:
    st = load_state()
    return jsonify(st.get("settings", {}))


@app.get("/api/client-ip")
def api_client_ip() -> ResponseReturnValue:
    """IP-Adresse der direkten Verbindung, nicht eines ungeprueften Forwarded-Headers."""
    return jsonify({"ip": request.remote_addr or ""})


@app.post("/api/settings")
def api_set_settings() -> ResponseReturnValue:
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    settings = st.get("settings", {})
    for k in ["startcards_base_url", "startcards_suffix"]:
        if k in payload:
            settings[k] = str(payload[k] or "")
    for key in ("auto_next_run_s", "stop_lockout_s"):
        if key in payload:
            try:
                settings[key] = str(max(0, int(payload[key])))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"{key} must be a number"}), 400
    if "starter_is_finish" in payload:
        settings["starter_is_finish"] = "1" if payload["starter_is_finish"] in (True, 1, "1", "true") else "0"
    if "taster_sounds" in payload:
        if not isinstance(payload["taster_sounds"], bool):
            return jsonify({"ok": False, "error": "taster_sounds must be a boolean"}), 400
        settings["taster_sounds"] = "1" if payload["taster_sounds"] else "0"
    for key, upper in (("low_battery_pct", 100), ("low_battery_min", 1440)):
        if key in payload:
            try:
                value = int(payload[key])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"{key} must be a number"}), 400
            if not 0 <= value <= upper:
                return jsonify({"ok": False, "error": f"{key} must be between 0 and {upper}"}), 400
            settings[key] = str(value)
    if "battery_shutdown_mv" in payload:
        value = payload["battery_shutdown_mv"]
        if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)):
            return jsonify({"ok": False, "error": "Abschaltspannung muss in Millivolt angegeben werden."}), 400
        value = int(value)
        if value != 0 and (not 3000 <= value <= 4200 or value % 10):
            return jsonify({
                "ok": False,
                "error": "Abschaltspannung muss 0 (aus) oder 3,00–4,20 V in 0,01-V-Schritten sein.",
            }), 400
        settings["battery_shutdown_mv"] = str(value)
    if "battery_zero_mv" in payload or "battery_full_mv" in payload:
        values = {}
        for key, default in (("battery_zero_mv", "3300"), ("battery_full_mv", "4000")):
            value = payload.get(key, settings.get(key, default))
            if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)):
                return jsonify({"ok": False, "error": "Akkugrenzen müssen in ganzen Millivolt angegeben werden."}), 400
            values[key] = int(value)
        zero, full = values["battery_zero_mv"], values["battery_full_mv"]
        if zero < 2500 or full > 4500 or full - zero < 100 or zero % 10 or full % 10:
            return jsonify({"ok": False, "error": "Akkugrenzen: 2,50–4,50 V in 0,01-V-Schritten; mindestens 0,10 V Abstand."}), 400
        settings.update({key: str(value) for key, value in values.items()})
    if "range_test_letter" in payload:
        letter = str(payload["range_test_letter"] or "").strip().upper()
        if letter and (len(letter) != 1 or letter not in TASTER_LETTERS):
            return jsonify({"ok": False, "error": "Ungültiger Tasterbuchstabe."}), 400
        settings["range_test_letter"] = letter
    if "range_test_on" in payload:
        settings["range_test_on"] = "1" if payload["range_test_on"] in (True, 1, "1", "true") else "0"
        if settings["range_test_on"] == "1" and not settings.get("range_test_letter"):
            return jsonify({"ok": False, "error": "Bitte zuerst einen Tasterbuchstaben eingeben."}), 400
    for key in ("alert_beep_yellow", "alert_beep_red"):
        if key in payload:
            settings[key] = "1" if payload[key] in (True, 1, "1", "true") else "0"
    for key, lower, upper in (
        ("alert_red_len_s", 1, 30),
        ("alert_red_every_s", 1, 3600),
        ("charger_wake_ms", 500, 30_000),
        ("charger_wake_gap_ms", 100, 30_000),
        ("charger_ota_hold_s", 0, 3600),
    ):
        if key in payload:
            try:
                value = int(payload[key])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"{key} must be a number"}), 400
            if not lower <= value <= upper:
                return jsonify({"ok": False, "error": f"{key} must be between {lower} and {upper}"}), 400
            settings[key] = str(value)
    if "charger_wake_pins" in payload:
        pins = _parse_wake_pins(payload["charger_wake_pins"])
        if pins is None:
            return jsonify({"ok": False, "error": "charger_wake_pins: 10 Zahlen von 0 bis 15, durch Komma getrennt"}), 400
        settings["charger_wake_pins"] = ",".join(str(p) for p in pins)
    if "charger_wake_order" in payload:
        order = _parse_wake_order(payload["charger_wake_order"])
        if order is None:
            return jsonify(
                {"ok": False, "error": "charger_wake_order: jede Slotnummer von 1 bis 10 genau einmal angeben"}
            ), 400
        settings["charger_wake_order"] = ",".join(str(slot) for slot in order)
    if "shutdown_grace_s" in payload:
        try:
            shutdown_grace_s = int(payload["shutdown_grace_s"])
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "shutdown_grace_s must be a number"}), 400
        if not 1 <= shutdown_grace_s <= 86_400:
            return jsonify(
                {"ok": False, "error": "shutdown_grace_s must be between 1 and 86400"}
            ), 400
        settings["shutdown_grace_s"] = str(shutdown_grace_s)
    st["settings"] = settings
    save_state(st)
    return jsonify({"ok": True, "settings": settings})


@app.get("/api/limits")
def api_get_limits() -> ResponseReturnValue:
    st = load_state()
    return jsonify({"limits": limits_module.merged(st.get("settings", {}).get("limits")),
                    "defaults": limits_module.defaults()})


@app.post("/api/limits")
def api_set_limits() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    if payload.get("reset") is True:
        new_limits: Any = limits_module.defaults()
    else:
        new_limits, error = limits_module.validate(payload.get("limits"))
        if error:
            return jsonify({"ok": False, "error": error}), 400
    st = load_state()
    settings = st.get("settings", {})
    settings["limits"] = new_limits
    st["settings"] = settings
    save_state(st)
    return jsonify({"ok": True, "limits": new_limits})


@app.post("/api/mode/release")
def api_release_competition() -> ResponseReturnValue:
    root = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not 8 <= len(request_id) <= 64:
        return jsonify({"ok": False, "error": "Ungueltige Freigabe-ID."}), 400

    if root.get("operating_mode") != MODE_DEMO:
        if root.get("release_request_id") == request_id:
            return jsonify({
                "ok": True,
                "mode": MODE_OFFICIAL,
                "mode_session_id": root.get("mode_session_id"),
                "release_notice_id": root.get("release_notice_id"),
                "mode_tasters": _mode_taster_status(root, now_ms()),
                "duplicate": True,
            })
        return jsonify({"ok": False, "error": "Der Wettkampf ist bereits freigegeben."}), 409

    expected_session = payload.get("expected_session_id")
    if expected_session is not None and expected_session != root.get("mode_session_id"):
        return jsonify({"ok": False, "error": "Der Demozustand hat sich inzwischen geaendert."}), 409

    now = now_ms()
    root.update({
        "triggers_per_run": {},
        "finish_per_run": {},
        "finish_assign": {},
        "finish_parked": {},
        "finish_adopted": {},
        "results": {},
        "aborted_attempts": [],
        "abort_requests": {},
        "starter_trigger_receipts": {},
        "starter_stop_events": {},
        "stopped_by_starter": [],
        "starter_stop_ts": {},
        "run_done_event_ts": {},
        "start_deviation": {},
        "prestart_presses": {},
        "deferred_presses": [],
        "start_locked_until_ms": 0,
        "unresolved_finish_presses": [],
        "unresolved_lane_presses": [],
        "reviewed_lane_presses": [],
        "ignored_trigger_receipts": {},
        "finish_resolution_receipts": {},
        "replay_pending_run": None,
        "current_run": _first_available_run(root),
        "current_attempt": 1,
        "run_finished_ts": None,
        "operating_mode": MODE_OFFICIAL,
        "mode_session_id": uuid.uuid4().hex,
        "release_notice_id": uuid.uuid4().hex,
        "mode_protocol_enforced": True,
        "mode_acknowledgements": {},
        "release_request_id": request_id,
        "competition_since_ms": now,
        "shutdown_until_ms": 0,
    })
    root.pop("demo_data", None)
    save_state(root)
    logger.warning(
        "Wettkampf freigegeben: session=%s notice=%s tasters=%d",
        root["mode_session_id"], root["release_notice_id"], len(root.get("tasters") or []),
    )
    mode_tasters = _mode_taster_status(root, now)
    return jsonify({
        "ok": True,
        "mode": MODE_OFFICIAL,
        "mode_session_id": root["mode_session_id"],
        "release_notice_id": root["release_notice_id"],
        "mode_tasters": mode_tasters,
        "offline_tasters": [item["mac"] for item in mode_tasters if not item["online"]],
        "unsupported_tasters": [item["mac"] for item in mode_tasters if not item["mode_supported"]],
    })


@app.post("/api/mode/ack")
def api_acknowledge_mode() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    mac = str(payload.get("mac") or "").strip()
    session_id = payload.get("mode_session_id")
    notice_id = payload.get("release_notice_id")
    if not mac or not isinstance(session_id, str) or not isinstance(notice_id, str):
        return jsonify({"ok": False, "error": "Ungueltige Modusbestaetigung."}), 400

    root = load_state()
    if (
        root.get("operating_mode") != MODE_OFFICIAL
        or session_id != root.get("mode_session_id")
        or notice_id != root.get("release_notice_id")
    ):
        return jsonify({"ok": False, "error": "Die Freigabemeldung ist nicht mehr aktuell."}), 409
    if not any(taster.get("mac") == mac for taster in root.get("tasters") or []):
        return jsonify({"ok": False, "error": "Taster ist nicht angemeldet."}), 404

    root.setdefault("mode_acknowledgements", {})[mac] = {
        "mode_session_id": session_id,
        "release_notice_id": notice_id,
        "ts": now_ms(),
    }
    save_state(root)
    return jsonify({"ok": True})


@app.post("/api/competition/end")
def api_end_competition() -> ResponseReturnValue:
    st = load_state()
    if st.get("operating_mode") == MODE_DEMO:
        return jsonify({
            "ok": False,
            "error": "Im Demomodus gibt es keinen Wettkampf zu beenden.",
        }), 409
    payload = request.get_json(force=True, silent=True) or {}
    shutdown_tasters = payload.get("shutdown_tasters", True)
    if not isinstance(shutdown_tasters, bool):
        return jsonify({"ok": False, "error": "shutdown_tasters must be a boolean"}), 400
    shutdown_grace_s = 0
    if shutdown_tasters:
        try:
            shutdown_grace_s = int(st.get("settings", {}).get("shutdown_grace_s", "10"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "invalid shutdown_grace_s setting"}), 500
        if not 1 <= shutdown_grace_s <= 86_400:
            return jsonify({"ok": False, "error": "invalid shutdown_grace_s setting"}), 500

    name = str(payload.get("name") or "").strip()[:80]
    has_review_data = any(st.get(key) for key in (
        "deferred_presses", "unresolved_lane_presses", "unresolved_finish_presses",
        "reviewed_lane_presses", "finish_resolution_receipts",
    ))
    automatic_archive = not name and has_review_data
    if automatic_archive:
        name = "Wettkampf " + time.strftime("%d.%m.%Y %H:%M", time.localtime(now_ms() / 1000))
    archive_id = None
    end_ts = now_ms()
    try:
        longterm_vitals.capture(redis_store, end_ts)
    except (redis.exceptions.RedisError, ValueError, TypeError):
        logger.exception("Langzeit-Vitaldaten konnten beim Wettkampfende nicht gespeichert werden")
        return jsonify({
            "ok": False,
            "error": "Langzeit-Vitaldaten konnten nicht gespeichert werden. Wettkampf nicht beendet.",
        }), 503
    if name:
        # Erst sichern, dann loeschen: schlaegt das Speichern fehl, bleibt der Wettkampf unveraendert
        try:
            archive_id = _archive_competition(st, name)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Archivieren fehlgeschlagen")
            return jsonify({"ok": False, "error": f"Archivieren fehlgeschlagen: {exc}"}), 500
    st["competition_since_ms"] = end_ts
    st.setdefault("settings", {})["taster_sounds"] = "1"
    # Der Vitalverlauf bleibt erhalten; die Buchstaben merken, damit er beschriftet bleibt
    for t in st.get("tasters", []):
        vitals_history.set_label(redis_store, str(t.get("mac")), t.get("letter"))

    st["shutdown_until_ms"] = now_ms() + shutdown_grace_s * 1000 if shutdown_tasters else 0
    st["startcards"] = {
        "loaded": False,
        "last_fetch_ts": None,
        "row_count": 0,
        "rows": [],
        "last_error": None,
        "source_url": None,
        "max_lane": 0,
        "runs": [],
    }
    st["results"] = {}
    if shutdown_tasters:
        st["tasters"] = []
        st["vitals"] = {}
        st["assignments"] = {"mapping": {}, "pending": {}, "last_update_ts": None}
    st["startcards_per_run"] = {}
    st["triggers_per_run"] = {}
    st["finish_per_run"] = {}
    st["finish_assign"] = {}
    st["finish_parked"] = {}
    st["finish_adopted"] = {}
    st["stopped_by_starter"] = []
    st["start_deviation"] = {}
    st["prestart_presses"] = {}
    st["deferred_presses"] = []
    st["starter_stop_ts"] = {}
    st["run_done_event_ts"] = {}
    st["current_run"] = 1
    st["current_attempt"] = 1
    st["start_locked_until_ms"] = 0
    st["aborted_attempts"] = []
    st["abort_requests"] = {}
    st["starter_trigger_receipts"] = {}
    st["starter_stop_events"] = {}
    st["unresolved_finish_presses"] = []
    st["unresolved_lane_presses"] = []
    st["reviewed_lane_presses"] = []
    st["ignored_trigger_receipts"] = {}
    st["finish_resolution_receipts"] = {}
    st["replay_pending_run"] = None
    st["run_finished_ts"] = None
    st["operating_mode"] = MODE_DEMO
    st["mode_session_id"] = uuid.uuid4().hex
    st["release_notice_id"] = None
    st["mode_protocol_enforced"] = False
    st["mode_acknowledgements"] = {}
    st.pop("release_request_id", None)
    st["demo_data"] = _new_demo_data(st)
    st["demo_data"]["session_id"] = st["mode_session_id"]
    save_state(st)
    _write_heats_xml(st)
    return jsonify(
        {
            "ok": True,
            "archive_id": archive_id,
            "archive_name": name if archive_id else None,
            "automatic_archive": automatic_archive,
            "shutdown_until_ms": st["shutdown_until_ms"],
            "shutdown_grace_s": shutdown_grace_s,
            "shutdown_tasters": shutdown_tasters,
        }
    )


def _archive_competition(st: State, name: str) -> str:
    """Sichert Ergebnisse, Rohdaten und Vitalverlauf des laufenden Wettkampfs im Archiv."""
    ended = now_ms()
    since = int(st.get("competition_since_ms") or 0)
    heats = _heats_for_xml(st)
    tasters = [{"mac": t.get("mac"), "letter": t.get("letter"), "name": t.get("name")} for t in st.get("tasters", [])]
    competition: dict[str, Any] = {
        "id": str(ended),
        "name": name,
        "since_ts": since,
        "ended_ts": ended,
        "app_version": APP_VERSION,
        "heats": [[run, attempt, {str(lane): ms for lane, ms in times.items()}] for run, attempt, times in heats],
        "xml": create_xml_heats(heats),
        "startcards_per_run": st.get("startcards_per_run") or {},
        "tasters": tasters,
        "vitals": {
            str(t["mac"]): vitals_history.history(redis_store, str(t["mac"]), since) for t in tasters if t["mac"]
        },
        "clock_offsets": {
            str(t["mac"]): vitals_history.clock_offset_history(redis_store, str(t["mac"]), since)
            for t in tasters if t["mac"]
        },
        "pi": {n: vitals_history.history_pi(redis_store, n, since) for n in ("Koffer-Pi", "Bad-Pi", "Pi")},
        "charger": vitals_history.history_charger(redis_store, since),
        "starts": vitals_history.starts(redis_store, since),
        "raw": {
            key: st.get(key)
            for key in (
                "triggers_per_run", "finish_per_run", "finish_assign", "finish_parked", "finish_adopted",
                "stopped_by_starter", "start_deviation", "aborted_attempts", "assignments",
                "deferred_presses", "unresolved_lane_presses", "unresolved_finish_presses",
                "reviewed_lane_presses", "finish_resolution_receipts",
            )
        },
    }
    competition["pi"] = {n: pts for n, pts in competition["pi"].items() if pts}
    archive.save(redis_store, competition)
    return competition["id"]


@app.get("/api/archive")
def api_archive_list() -> ResponseReturnValue:
    return jsonify({"items": archive.list_all(redis_store)})


@app.get("/api/archive/<cid>")
def api_archive_get(cid: str) -> ResponseReturnValue:
    data = archive.load(redis_store, cid)
    if data is None:
        return jsonify({"ok": False, "error": "Wettkampf nicht gefunden."}), 404
    data.pop("raw", None)  # Rohdaten bleiben im Archiv, die Oberflaeche braucht sie nicht
    data.pop("charger_slots", None)  # Alte Archive enthalten nicht mehr angezeigte Ladeplatz-Verlaeufe
    return jsonify(data)


@app.get("/api/archive/<cid>/heats.xml")
def api_archive_xml(cid: str) -> ResponseReturnValue:
    data = archive.load(redis_store, cid)
    if data is None:
        return jsonify({"ok": False, "error": "Wettkampf nicht gefunden."}), 404
    return Response(
        data.get("xml") or "",
        mimetype="application/xml",
        headers={"Content-Disposition": f'attachment; filename="heats-{cid}.xml"'},
    )


@app.get("/api/archive/<cid>/raw.json")
def api_archive_raw(cid: str) -> ResponseReturnValue:
    data = archive.load(redis_store, cid)
    if data is None:
        return jsonify({"ok": False, "error": "Wettkampf nicht gefunden."}), 404
    return Response(
        json.dumps(data, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="wettkampf-{cid}.json"'},
    )


@app.delete("/api/archive/<cid>")
def api_archive_delete(cid: str) -> ResponseReturnValue:
    if not archive.delete(redis_store, cid):
        return jsonify({"ok": False, "error": "Wettkampf nicht gefunden."}), 404
    return jsonify({"ok": True})


@app.get("/api/runs")
def api_get_runs():
    st = _active_state(load_state())
    return jsonify(st["current_run"])


@app.get("/api/assignments")
def api_get_assignments():
    st = load_state()
    return jsonify(st["assignments"])


TASTER_ONLINE_TIMEOUT_MS: Final[int] = 30_000


def _clock_sync_status(st: State, now: int) -> dict[str, Any]:
    mapping = (st.get("assignments") or {}).get("mapping") or {}
    macs = sorted({str(mac) for role, mac in mapping.items() if mac and role != INFO_KEY})
    if not macs:
        return {
            "ready": False,
            "message": "Noch keine Taster zugeordnet. Bitte zuerst Starter- und Bahntaster zuordnen.",
        }

    tasters_by_mac = {str(t.get("mac")): t for t in st.get("tasters", [])}
    vitals = st.get("vitals") or {}
    waiting: list[str] = []
    for mac in macs:
        taster = tasters_by_mac.get(mac) or {}
        letter = taster.get("letter") or mac[-4:]
        vital = vitals.get(mac) or {}
        if not vital.get("ts") or now - int(vital["ts"]) > TASTER_ONLINE_TIMEOUT_MS:
            waiting.append(f"Taster {letter} ist offline")
            continue

        if vital.get("clock_synced") is not True:
            waiting.append(f"Taster {letter}: warte auf SNTP-Synchronisierung")
            continue
        try:
            sync_age_ms = int(vital["clock_sync_age_ms"])
        except (KeyError, TypeError, ValueError):
            waiting.append(f"Taster {letter}: SNTP-Status fehlt")
            continue
        sync_age_ms += max(0, now - int(vital["ts"]))
        if sync_age_ms < 0 or sync_age_ms > TASTER_CLOCK_SYNC_MAX_AGE_MS:
            waiting.append(f"Taster {letter}: SNTP-Synchronisierung ist zu alt")

    if waiting:
        return {
            "ready": False,
            "message": "Zeitabgleich noch nicht bereit: " + "; ".join(waiting)
            + ". Bitte warten, bis der Status grün ist.",
        }
    return {
        "ready": True,
        "message": f"SNTP-Zeit aller {len(macs)} zugeordneten Taster ist aktuell. Start möglich.",
    }


def _taster_with_vitals(
    taster: Taster, vitals: dict[str, Vital], now: Optional[int] = None
) -> dict[str, Any]:
    """Taster-Eintrag um Vitaldaten und Online-Status (anhand des letzten Vitals-ts) ergaenzen."""
    v = vitals.get(taster.get("mac")) or {}
    last_seen = v.get("ts")
    current_time = now_ms() if now is None else now
    return {
        **taster,
        "battery": v.get("battery"),
        "battery_raw": v.get("battery_raw"),
        "rssi": v.get("rssi"),
        "vbat": v.get("vbat"),
        "temp": v.get("temp"),
        "humidity": v.get("humidity"),
        "fw": v.get("fw"),
        "ssid": v.get("ssid"),
        "last_seen_ts": last_seen,
        "online_since": v.get("online_since"),
        "online": bool(last_seen) and current_time - int(last_seen) <= TASTER_ONLINE_TIMEOUT_MS,
    }


@app.get("/api/mapping")
def get_mapping():
    st = _active_state(load_state())
    startcards = st.get("startcards", {})
    max_lane = (
        state_store.DEMO_LANE_COUNT
        if startcards.get("synthetic")
        else int(startcards.get("max_lane", 0) or 0)
    )
    current_mapping = st.get("assignments", {}).get("mapping", {})

    tasters = [_taster_with_vitals(t, st.get("vitals", {})) for t in st.get("tasters", [])]
    mac_to_taster = {t.get("mac"): t for t in tasters}
    # Create a complete mapping for all lanes from 1 to max_lane
    full_mapping = {
        str(lane): mac_to_taster.get(current_mapping.get(str(lane)))
        for lane in range(1, max_lane + 1)
    }
    starter_taster = mac_to_taster.get(current_mapping.get(STARTER_KEY))
    finish_taster = mac_to_taster.get(current_mapping.get(FINISH_KEY))
    info_taster = mac_to_taster.get(current_mapping.get(INFO_KEY))

    # Get the set of MAC addresses that are already assigned to a lane
    mapped_macs = set(current_mapping.values())
    pending_map = st.get("assignments", {}).get("pending", {}) or {}
    pending_by_mac = {mac: lane_key for lane_key, mac in pending_map.items()}
    # Filter tasters whose MAC is not in the mapped_macs set
    unmapped_tasters = [
        {**t, "pending_lane": pending_by_mac.get(t.get("mac"))}
        for t in tasters
        if t.get("mac") not in mapped_macs
    ]

    return jsonify(
        {
            "mapping": full_mapping,
            "starter": starter_taster,
            "finish": finish_taster,
            "info": info_taster,
            "unmapped_taster": unmapped_tasters,
        }
    )


@app.get("/api/assignments/mapping")
def get_mapping_endpoint():
    """Returns the mapping for all available lanes based on max_lane."""
    st = _active_state(load_state())
    startcards = st.get("startcards", {})
    max_lane = (
        state_store.DEMO_LANE_COUNT
        if startcards.get("synthetic")
        else int(startcards.get("max_lane", 0) or 0)
    )
    current_mapping = st.get("assignments", {}).get("mapping", {})

    # Create a complete mapping for all lanes from 1 to max_lane
    full_mapping = {str(lane): current_mapping.get(str(lane)) for lane in range(1, max_lane + 1)}

    return jsonify({"ok": True, "max_lane": max_lane, "mapping": full_mapping})


@app.post("/api/assignments")
def api_post_assignments():
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    if "mapping" in payload:
        st["assignments"]["mapping"] = payload["mapping"]
        st["assignments"]["last_update_ts"] = now_ms()
        save_state(st)
    return jsonify({"ok": True, "assignments": st["assignments"]})


@app.post("/api/unassign")
def api_post_unassign():
    """Removes any MAC address assignment from a specific lane."""
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    lane = payload.get("lane")

    if not lane:
        return jsonify({"ok": False, "error": "missing lane"}), 400

    lane_key = str(lane)
    current_mapping = st["assignments"]["mapping"]
    had_pending = st["assignments"].setdefault("pending", {}).pop(lane_key, None) is not None

    if lane_key in current_mapping:
        del current_mapping[lane_key]
        st["assignments"]["last_update_ts"] = now_ms()
        save_state(st)
        return jsonify({"ok": True, "mapping": current_mapping})

    if had_pending:
        save_state(st)
    return jsonify({"ok": True, "message": "lane was not assigned"})


@app.post("/api/cancel-pending")
def api_cancel_pending():
    """Verwirft einen vorgemerkten Tausch (Bereitschaft) fuer eine Bahn bzw. den Starter."""
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    lane = payload.get("lane")
    if not lane:
        return jsonify({"ok": False, "error": "missing lane"}), 400
    pending = st["assignments"].setdefault("pending", {})
    removed = pending.pop(str(lane), None) is not None
    if removed:
        st["assignments"]["last_update_ts"] = now_ms()
        save_state(st)
    return jsonify({"ok": True, "removed": removed})


def _run_in_progress(st: State) -> bool:
    """True, wenn der aktuelle Versuch gestartet und noch nicht abgeschlossen ist."""
    run = st.get("current_run")
    if run is None or str(run).strip() == "":
        return False
    key = _attempt_key(int(run), int(st.get("current_attempt") or 1))
    presses = (st.get("triggers_per_run") or {}).get(key) or {}
    return bool(presses.get(STARTER_KEY)) and st.get("run_finished_ts") is None


def _try_pending_swap(st: State, mac: str) -> Optional[str]:
    """
    Fuehrt einen vorgemerkten Taster-Tausch aus, wenn dieser Taster zum ersten Mal gedrueckt wird.

    Returns:
        Lane-Schluessel nach erfolgtem Tausch, "waiting" (Lauf laeuft noch) oder None (kein Tausch vorgemerkt).
    """
    pending = (st.get("assignments") or {}).get("pending") or {}
    lane_key = next((k for k, v in pending.items() if v == mac), None)
    if lane_key is None:
        return None
    if _run_in_progress(st):
        return "waiting"
    mapping = st["assignments"]["mapping"]
    for key, mapped in list(mapping.items()):
        if mapped == mac:
            del mapping[key]
    mapping[lane_key] = mac
    del pending[lane_key]
    st["assignments"]["last_update_ts"] = now_ms()
    return lane_key


@app.post("/api/assign")
def api_post_assign():
    """
    Assigns a MAC address to a specific lane.

    Ist die Bahn schon mit einem anderen Taster belegt und der neue Taster noch ohne Rolle,
    wird der Tausch nur vorgemerkt (Bereitschaft). Er greift beim ersten Druck des neuen
    Tasters, wenn kein Lauf laeuft. Mit "immediate": true wird sofort getauscht.
    """
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    mac = payload.get("mac")
    lane = payload.get("lane")

    if not mac or not lane:
        return jsonify({"ok": False, "error": "missing mac or lane"}), 400

    lane_key = str(lane)
    if lane_key == INFO_KEY and os.environ.get("ROLLE") == "bad":
        return jsonify({"ok": False, "error": "Der Info-Taster kann nur dem Koffer-Pi zugeordnet werden."}), 400
    current_mapping = st["assignments"]["mapping"]
    pending = st["assignments"].setdefault("pending", {})

    expected = payload.get("expected_assignment")
    if expected is not None and (
        not isinstance(expected, dict)
        or set(expected) != {"active", "pending"}
        or any(value is not None and (not isinstance(value, str) or not value)
               for value in expected.values())
    ):
        return jsonify({"ok": False, "error": "Ungueltiger Zuordnungsstand."}), 400
    target_changed = (
        current_mapping.get(lane_key) != expected["active"]
        or pending.get(lane_key) != expected["pending"]
    ) if expected is not None else bool(current_mapping.get(lane_key) or pending.get(lane_key))
    if payload.get("only_if_free") is True and (
        not any(t.get("mac") == mac for t in st.get("tasters", []))
        or mac in current_mapping.values()
        or mac in pending.values()
        or target_changed
    ):
        return jsonify({
            "ok": False,
            "error": "Taster oder Zuordnung ist nicht mehr frei. Bitte Ansicht aktualisieren.",
        }), 409

    occupant = current_mapping.get(lane_key)
    if (
        lane_key != INFO_KEY
        and occupant
        and occupant != mac
        and mac not in current_mapping.values()
        and not payload.get("immediate")
    ):
        for key, value in list(pending.items()):
            if value == mac:
                del pending[key]
        pending[lane_key] = mac
        st["assignments"]["last_update_ts"] = now_ms()
        save_state(st)
        return jsonify({"ok": True, "pending": True, "mapping": current_mapping, "pending_map": pending})

    # Remove this MAC from any other lanes it might be assigned to
    for key, value in list(current_mapping.items()):
        if value == mac:
            del current_mapping[key]
    for key, value in list(pending.items()):
        if value == mac or key == lane_key:
            del pending[key]

    # Assign the new MAC to the lane
    current_mapping[lane_key] = mac
    st["assignments"]["last_update_ts"] = now_ms()

    save_state(st)
    return jsonify({"ok": True, "mapping": current_mapping})


@app.post("/api/taster/preselect")
def api_taster_preselect() -> ResponseReturnValue:
    root = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    mac = str(payload.get("mac") or "").strip()
    lane_key = str(payload.get("lane") or "").strip().lower()
    request_mode = payload.get("mode")
    request_session = payload.get("mode_session_id")
    if not mac or not lane_key:
        return jsonify({"ok": False, "error": "Taster und Funktion muessen angegeben sein."}), 400
    if (
        request_mode not in (None, root.get("operating_mode", MODE_OFFICIAL))
        or request_session not in (None, root.get("mode_session_id"))
        or (
            root.get("mode_protocol_enforced")
            and (request_mode != root.get("operating_mode") or request_session != root.get("mode_session_id"))
        )
    ):
        return jsonify({"ok": False, "error": "Der Betriebszustand hat sich inzwischen geaendert."}), 409
    valid_lane = lane_key in (STARTER_KEY, FINISH_KEY, INFO_KEY) or (
        lane_key.isdigit() and 1 <= int(lane_key) <= INFO_LANES_MAX
    )
    if not valid_lane:
        return jsonify({"ok": False, "error": "Unbekannte Tasterfunktion."}), 400
    if lane_key == INFO_KEY and os.environ.get("ROLLE") == "bad":
        return jsonify({"ok": False, "error": "Der Info-Taster kann nur dem Koffer-Pi zugeordnet werden."}), 400
    if not any(taster.get("mac") == mac for taster in root.get("tasters") or []):
        return jsonify({"ok": False, "error": "Taster ist nicht angemeldet."}), 404

    assignments = root.setdefault("assignments", {"mapping": {}, "pending": {}})
    mapping = assignments.setdefault("mapping", {})
    pending = assignments.setdefault("pending", {})
    if mac in mapping.values():
        return jsonify({"ok": False, "error": "Taster hat bereits eine Funktion."}), 409
    existing_pending = next((role for role, value in pending.items() if value == mac), None)
    if existing_pending == lane_key:
        return jsonify({"ok": True, "pending": True, "lane": lane_key})
    if existing_pending is not None:
        return jsonify({"ok": False, "error": "Fuer diesen Taster ist bereits eine Funktion vorgemerkt."}), 409
    if lane_key in pending and pending[lane_key] != mac:
        return jsonify({"ok": False, "error": "Fuer diese Funktion ist bereits ein Taster vorgemerkt."}), 409
    if _run_in_progress(_active_state(root)):
        return jsonify({"ok": False, "error": "Funktion kann erst nach Laufende vorgemerkt werden."}), 409

    pending[lane_key] = mac
    assignments["last_update_ts"] = now_ms()
    save_state(root)
    return jsonify({"ok": True, "pending": True, "lane": lane_key})


@app.get("/api/vitals")
def api_get_vitals():
    st = load_state()
    return jsonify(st["vitals"])


@app.post("/api/vitals")
def api_post_vitals():
    """Update Vitals from specified MAC address."""
    steps: dict[str, float] = {}
    with _measure_step(steps, "zustand_laden"):
        st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    mac = payload.get("mac")
    if not mac:
        return jsonify({"ok": False, "error": "missing mac"}), 400
    received_ts = now_ms()
    new_vital: Vital = {
        "battery": payload.get("battery"),
        "temp": payload.get("temp"),
        "humidity": payload.get("humidity"),
        # Der Server-Zeitstempel zaehlt, die Uhr des Tasters ist beim Start evtl. nicht synchron
        "ts": received_ts,
        "vbat": payload.get("vbat"),
        "rssi": payload.get("rssi"),
        "fw": payload.get("fw"),
        "uptime_s": payload.get("uptime_s"),
        "ssid": payload.get("ssid"),
        "wv": payload.get("wv") if isinstance(payload.get("wv"), int) else None,
        "clock_synced": payload.get("clock_synced") is True,
        "clock_sync_age_ms": (
            payload.get("clock_sync_age_ms")
            if isinstance(payload.get("clock_sync_age_ms"), int)
            and payload.get("clock_sync_age_ms") >= 0
            else None
        ),
    }
    if isinstance(payload.get("trigger_rejected"), bool):
        new_vital["trigger_rejected"] = payload["trigger_rejected"]
    if isinstance(payload.get("trigger_rejection_seen"), bool):
        new_vital["trigger_rejection_seen"] = payload["trigger_rejection_seen"]
    raw_battery = payload.get("battery_raw")
    if isinstance(raw_battery, (int, float)) and not isinstance(raw_battery, bool) and 0 <= raw_battery <= 100:
        new_vital["battery_raw"] = raw_battery
    # Beginn der aktuellen Online-Phase: bleibt, solange die Meldungen nicht laenger als der Timeout ausbleiben
    prev = st["vitals"].get(mac) or {}
    calibration = (st.get("battery_calibrations") or {}).get(str(mac))
    if isinstance(calibration, dict):
        battery_calibration.record_vital(
            calibration,
            prev,
            new_vital,
            _int_setting(st, "battery_shutdown_mv", 3300),
            TASTER_ONLINE_TIMEOUT_MS,
        )
    prev_ts = prev.get("ts")
    continuing = prev_ts and new_vital["ts"] - int(prev_ts) <= TASTER_ONLINE_TIMEOUT_MS
    new_vital["online_since"] = (prev.get("online_since") or prev_ts) if continuing else new_vital["ts"]
    st["vitals"][mac] = new_vital
    # Einweg-Messungen enthalten WLAN-Laufzeit und werden daher nie als Zeitkorrektur angewandt.
    clock_ms = payload.get("clock_ms")
    clock_sample = None
    if isinstance(clock_ms, (int, float)) and clock_ms > 1_700_000_000_000:
        clock_sample = (received_ts - int(clock_ms), 0)
    known_taster = next((t for t in st["tasters"] if t.get("mac") == mac), None)
    rules = (
        limits_module.merged(st.get("settings", {}).get("limits"))["taster"]
        if known_taster else None
    )
    role = _taster_log_role(st, str(mac)) if known_taster else None
    with _measure_step(steps, "zustand_speichern"):
        save_state(st)
    _release_state_lock()
    if clock_sample is not None:
        with _measure_step(steps, "uhrverlauf"):
            vitals_history.add_clock_offset(
                redis_store, str(mac), received_ts, clock_sample[0], clock_sample[1]
            )
    with _measure_step(steps, "vitalverlauf"):
        vitals_history.add(redis_store, str(mac), new_vital["ts"], dict(new_vital))
    if known_taster and rules is not None and role is not None:
        with _measure_step(steps, "diagnose"):
            vitals_history.set_label(redis_store, str(mac), known_taster.get("letter"))
            observations = dict(new_vital)
            observations["battery"] = new_vital.get("battery_raw", new_vital["battery"])
            device_logs.record_observations(
                redis_store, mac, observations, rules, role, new_vital["ts"],
            )
        if "logs" in payload:
            with _measure_step(steps, "geraetelog"):
                device_logs.save_snapshot(
                    redis_store, "taster", mac, payload.get("fw"), payload.get("uptime_s"),
                    payload.get("logs"), new_vital["ts"],
                )
    _log_slow_telemetry(steps)
    return jsonify({
        "ok": True,
        "vital": new_vital,
        "taster_sounds": 1 if st.get("settings", {}).get("taster_sounds", "1") == "1" else 0,
    })


@app.post("/api/charger")
def api_post_charger():
    """Statusmeldung der Ladeplatine des Ladekoffers (ohne Anmeldung, wie die Taster)."""
    steps: dict[str, float] = {}
    payload = request.get_json(force=True, silent=True)
    status = ladekoffer.sanitize(payload)
    if status is None:
        return jsonify({"ok": False, "error": "invalid payload"}), 400
    # Der Server-Zeitstempel zaehlt, die Platine hat keine Uhr
    status["ts"] = now_ms()
    with _measure_step(steps, "kofferstatus"):
        ladekoffer.save(redis_store, status)
    lock_error = _acquire_state_lock()
    if lock_error is not None:
        return lock_error
    try:
        with _measure_step(steps, "zustand_laden"):
            st = load_state()
        now = status["ts"]
        reply: dict[str, Any] = {"ok": True, "wake": _wake_config(st)}
        if payload.get("sleep_unassigned") is True:
            grace_s = max(1, _int_setting(st, "shutdown_grace_s", 10))
            sleeping = {
                mac: until
                for mac, until in (st.get("sleep_until") or {}).items()
                if int(until) > now
            }
            targets = [
                str(t["mac"])
                for t in st.get("tasters", [])
                if t.get("mac") and not _taster_has_task(st, str(t["mac"]))
            ]
            for mac in targets:
                sleeping[mac] = now + grace_s * 1000
            if targets:
                st["sleep_until"] = sleeping
                save_state(st)
            reply["sleep_unassigned_ack"] = True
            reply["sleep_unassigned_count"] = len(targets)
            logger.info("Ladekoffer: %d nicht zugeordnete Taster werden schlafen geschickt", len(targets))
        pending = st.get("charger_manual_wake")
        wake_ack = payload.get("wake_ack") if isinstance(payload, dict) else None
        if pending and wake_ack == pending.get("id"):
            result = {
                "id": pending["id"],
                "slot": pending["slot"],
                "status": "completed",
                "completed_ts": now,
            }
            _record_manual_wake_result(st, result)
            st["charger_manual_wake"] = None
            reply["wake_ack"] = wake_ack
            pending = None
            save_state(st)
        elif isinstance(wake_ack, str):
            completed = next(
                (result for result in st.get("charger_manual_wake_results", []) if result.get("id") == wake_ack),
                None,
            )
            if completed:
                if completed.get("status") == "expired":
                    completed["status"] = "completed"
                    completed["completed_ts"] = now
                    save_state(st)
                reply["wake_ack"] = wake_ack

        if pending and now >= int(pending.get("expires_ts") or 0):
            _record_manual_wake_result(st, {
                "id": pending["id"],
                "slot": pending["slot"],
                "status": "expired",
                "completed_ts": now,
            })
            st["charger_manual_wake"] = None
            pending = None
            save_state(st)
        reply["manual_wake"] = (
            {"id": pending["id"], "slot": pending["slot"]}
            if pending else None
        )
        reply["ota_hold_ms"] = _ota_hold_ms(st)
        _release_state_lock()
        with _measure_step(steps, "alarmstatus"):
            yellow, red = _system_alert_texts(st, now)
            _store_alert_state(yellow, red, now)
            reply["beep"] = _beep_config(st, now)
        with _measure_step(steps, "ota"):
            ota = charger_firmware.offer(redis_store, str(status.get("fw") or ""))
    except redis.RedisError:
        logger.warning("Redis nicht erreichbar; Ladekoffer-Status wird nur im Arbeitsspeicher gehalten")
        st = _default_state()
        reply = {
            "ok": True,
            "wake": _wake_config(st),
            "beep": {"yellow_on": 0, "yellow_seq": 0, "red_on": 0, "red_ms": 2000, "red_every_ms": 10000},
        }
        ota = None
    finally:
        _release_state_lock()
    if "logs" in payload:
        with _measure_step(steps, "geraetelog"):
            device_logs.save_snapshot(
                redis_store, "charger", status.get("mac"), status.get("fw"), status.get("uptime_s"),
                payload.get("logs"), status["ts"],
            )
    with _measure_step(steps, "kofferverlauf"):
        vitals_history.add_charger(redis_store, status["ts"], status)
    _log_slow_telemetry(steps)
    if ota:
        reply["ota"] = ota
    return jsonify(reply)


@app.post("/api/charger/wake")
def api_request_charger_wake() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    slot = payload.get("slot") if isinstance(payload, dict) else None
    wake_all = isinstance(payload, dict) and payload.get("all") is True
    if wake_all and "slot" in payload:
        return jsonify({"ok": False, "error": "Entweder alle oder einen einzelnen Platz auswählen."}), 400
    if not wake_all and (isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= ladekoffer.SLOT_COUNT):
        return jsonify({"ok": False, "error": "slot must be an integer from 1 to 10"}), 400
    if wake_all:
        slot = 0

    now = now_ms()
    charger = ladekoffer.evaluate(ladekoffer.load(redis_store), now)
    charger_status = charger.get("status")
    if not charger.get("online") or not isinstance(charger_status, dict):
        return jsonify({"ok": False, "error": "Der Ladekoffer ist offline."}), 409
    if charger_status.get("wake_active"):
        return jsonify({"ok": False, "error": "Der Ladekoffer führt gerade einen Weckvorgang aus."}), 409

    if wake_all:
        version = firmware_store.parse_tag(charger_status.get("fw") or "")
        if version is None or version < (0, 7, 24):
            return jsonify({"ok": False, "error": "Alle starten erfordert Ladekoffer-Firmware ab v0.7.24."}), 409
    else:
        charger_slot = next((item for item in charger_status.get("slots", []) if item["n"] == slot), None)
        if not charger_slot:
            return jsonify({"ok": False, "error": f"Platz {slot} ist beim Ladekoffer unbekannt."}), 409
        if charger_slot["fault"]:
            return jsonify({"ok": False, "error": f"Platz {slot} meldet einen Fehler."}), 409

    st = load_state()
    pending = st.get("charger_manual_wake")
    if pending and now < int(pending.get("expires_ts") or 0):
        return jsonify({"ok": False, "error": "Ein anderer Weckbefehl wird noch ausgeführt."}), 409
    if pending:
        _record_manual_wake_result(st, {
            "id": pending["id"],
            "slot": pending["slot"],
            "status": "expired",
            "completed_ts": now,
        })

    request_id = uuid.uuid4().hex
    st["charger_manual_wake"] = {
        "id": request_id,
        "slot": slot,
        "requested_ts": now,
        "expires_ts": now + (ALL_WAKE_TIMEOUT_MS if wake_all else MANUAL_WAKE_TIMEOUT_MS),
    }
    save_state(st)
    return jsonify({"ok": True, "id": request_id, "status": "queued",
                    "timeout_ms": ALL_WAKE_TIMEOUT_MS if wake_all else MANUAL_WAKE_TIMEOUT_MS}), 202


@app.get("/api/charger/wake/<request_id>")
def api_get_charger_wake(request_id: str) -> ResponseReturnValue:
    st = load_state()
    pending = st.get("charger_manual_wake")
    if pending and pending.get("id") == request_id:
        status = "expired" if now_ms() >= int(pending.get("expires_ts") or 0) else "queued"
        return jsonify({"ok": True, "id": request_id, "slot": pending["slot"], "status": status})
    result = next(
        (item for item in reversed(st.get("charger_manual_wake_results", [])) if item.get("id") == request_id),
        None,
    )
    if result:
        return jsonify({"ok": True, **result})
    return jsonify({"ok": False, "error": "Weckbefehl nicht gefunden."}), 404


@app.get("/api/charger/firmware")
def api_charger_firmware_download():
    """Firmware-Datei fuer den Ladekoffer (ohne Anmeldung, nur wenn ein Update bereitliegt)."""
    if charger_firmware.meta(redis_store) is None:
        abort(404)
    return send_file(charger_firmware.FILE, mimetype="application/octet-stream", conditional=False)


@app.get("/api/charger-firmware")
def api_charger_firmware_info():
    status = ladekoffer.load(redis_store)
    error = None
    releases: list[dict[str, Any]] = []
    try:
        releases = [{k: v for k, v in r.items() if k != "url"} for r in charger_firmware.list_releases()]
    except Exception as exc:  # Netzwerk, JSON, Rate-Limit
        error = f"GitHub nicht erreichbar: {exc}"
    return jsonify({
        "uploaded": charger_firmware.meta(redis_store),
        "running": status.get("fw") if status else None,
        "releases": releases,
        "error": error,
    })


@app.post("/api/charger-firmware/deploy")
def api_charger_firmware_deploy():
    """Gewaehlte Version von GitHub laden und dem Koffer anbieten."""
    tag = str((request.get_json(silent=True) or {}).get("tag", ""))
    if firmware_store.parse_tag(tag) is None:
        return jsonify({"ok": False, "error": "Ungueltige Version"}), 400
    try:
        meta = charger_firmware.download_release(redis_store, tag)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Download fehlgeschlagen: {exc}"}), 502
    logger.info("Koffer-Firmware %s von GitHub geladen", tag)
    return jsonify({"ok": True, "uploaded": meta})


@app.post("/api/charger-firmware")
def api_charger_firmware_upload():
    file = request.files.get("file")
    if file is None:
        return jsonify({"ok": False, "error": "Keine Datei gewaehlt."}), 400
    data = file.read(charger_firmware.MAX_SIZE + 1)
    try:
        meta = charger_firmware.save(redis_store, data)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    logger.info("Koffer-Firmware %s hochgeladen", meta["version"])
    return jsonify({"ok": True, "uploaded": meta})


@app.delete("/api/charger-firmware")
def api_charger_firmware_delete():
    charger_firmware.clear(redis_store)
    return jsonify({"ok": True})


ALERT_STATE_KEY: Final[str] = "ALERT_STATE"
ALERT_STALE_MS: Final[int] = 30_000
ALERT_REPEAT_MUTE_MS: Final[int] = 30 * 60_000


def _alert_state() -> dict[str, Any]:
    raw = redis_store.get(ALERT_STATE_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _alert_identity(text: str) -> str:
    text = text[:200]
    text = re.sub(r"\s*\(-?\d+(?:[.,]\d+)?\s*(?:%|V|°C|dBm|s)\)", "", text)
    return re.sub(r"\s*\(zuletzt vor [^)]*\)", "", text)


def _current_pi_alert_nodes(now: int) -> list[dict[str, Any]]:
    with _PI_ALERT_STATUS_LOCK:
        ts = int(_PI_ALERT_STATUS.get("ts") or 0)
        nodes = [dict(node) for node in _PI_ALERT_STATUS.get("nodes", [])]
    if not ts:
        return []
    if now - ts > ALERT_STALE_MS:
        return [{"name": name, "reachable": False} for name in _info_pi_names()]
    return nodes


def _system_alert_texts(st: State, now: int) -> tuple[list[str], list[str]]:
    alerts: dict[str, list[str]] = {"warning": [], "danger": []}
    rules = limits_module.merged(st.get("settings", {}).get("limits"))

    def add_metric(who: str, value: Any, rule: dict[str, Any], label: str, decimals: int, unit: str) -> None:
        if value is None or not isinstance(rule.get("values"), list) or len(rule["values"]) != 2:
            return
        try:
            number = float(value)
            warn, critical = (float(limit) for limit in rule["values"])
        except (TypeError, ValueError):
            return
        if not math.isfinite(number):
            return
        if rule.get("dir") == "low":
            level = "danger" if number <= critical else "warning" if number <= warn else None
        else:
            level = "danger" if number >= critical else "warning" if number >= warn else None
        if level:
            word = "kritisch" if level == "danger" else "auffällig"
            alerts[level].append(f"{who}: {label} {word} ({number:.{decimals}f} {unit}).")

    assignments = (st.get("assignments") or {}).get("mapping") or {}
    role_by_mac: dict[str, str] = {}
    for key, label in ((STARTER_KEY, "Starter"), (FINISH_KEY, "Zieleinlauf")):
        mac = assignments.get(key)
        if mac:
            role_by_mac[str(mac)] = label
    info_mac = assignments.get(INFO_KEY)
    for lane, mac in assignments.items():
        if mac and lane not in (STARTER_KEY, FINISH_KEY, INFO_KEY):
            role_by_mac[str(mac)] = f"Bahn {lane}"
    mapped_macs = {str(mac) for mac in assignments.values() if mac}

    for taster in st.get("tasters") or []:
        mac = taster.get("mac")
        if mac and mac == info_mac:
            continue
        who = f"Taster {taster.get('letter') or '?'}"
        role = role_by_mac.get(str(mac)) if mac else None
        if mac and str(mac) in mapped_macs and role is None:
            continue
        vital_taster = _taster_with_vitals(taster, st.get("vitals") or {}, now)
        if not vital_taster["online"]:
            if role:
                alerts["danger"].append(f"{who} ({role}) ist offline.")
            continue
        taster_rules = rules["taster"]
        battery = vital_taster.get("battery_raw")
        if battery is None:
            battery = vital_taster.get("battery")
        add_metric(who, battery, taster_rules["battery"], "Akku", 0, "%")
        add_metric(who, vital_taster.get("vbat"), taster_rules["vbat"], "Akkuspannung", 2, "V")
        add_metric(who, vital_taster.get("temp"), taster_rules["temp"], "Temperatur", 1, "°C")
        add_metric(who, vital_taster.get("humidity"), taster_rules["humidity"], "Luftfeuchte", 0, "%")
        add_metric(who, vital_taster.get("rssi"), taster_rules["rssi"], "WLAN-Signal", 0, "dBm")

    for node in _current_pi_alert_nodes(now):
        who = node.get("name") or "Pi"
        if not node.get("reachable"):
            alerts["danger"].append(f"{who}: nicht erreichbar.")
            continue
        pi_rules = rules["pi"]
        add_metric(who, node.get("cpu_temp"), pi_rules["cpu_temp"], "CPU-Temperatur", 1, "°C")
        add_metric(who, node.get("cpu_percent"), pi_rules["cpu_percent"], "CPU-Last", 0, "%")
        add_metric(who, node.get("mem_percent"), pi_rules["mem_percent"], "Speicher", 0, "%")
        add_metric(who, node.get("disk_percent"), pi_rules["disk_percent"], "SD-Karte", 0, "%")

    charger = ladekoffer.evaluate(ladekoffer.load(redis_store), now)
    if charger.get("known"):
        for message in charger.get("messages") or []:
            if message.get("level") == "error":
                alerts["danger"].append(message["text"])
            elif message.get("level") == "warn":
                alerts["warning"].append(message["text"])
        status = charger.get("status") if charger.get("online") else None
        if status:
            charger_rules = rules["charger"]
            add_metric("Ladekoffer", status.get("temp"), charger_rules["temp"], "Temperatur", 1, "°C")
            add_metric("Ladekoffer", status.get("humidity"), charger_rules["humidity"], "Luftfeuchte", 0, "%")
            add_metric("Ladekoffer", status.get("rssi"), charger_rules["rssi"], "WLAN-Signal", 0, "dBm")

    return alerts["warning"], alerts["danger"]


def _retain_muted(
    previous: dict[str, Any], current: set[str], previous_current: set[str],
    muted_key: str, until_key: str, now: int,
) -> tuple[list[str], dict[str, int]]:
    previous_muted = set(previous.get(muted_key) or [])
    previous_until = previous.get(until_key)
    previous_until = previous_until if isinstance(previous_until, dict) else {}
    retained: set[str] = set()
    retained_until: dict[str, int] = {}
    for identity in previous_muted:
        raw_until = previous_until.get(identity)
        try:
            muted_until = int(raw_until) if raw_until is not None else None
        except (TypeError, ValueError):
            muted_until = None
        was_active = identity in previous_current
        is_active = identity in current
        if is_active and (was_active or (muted_until is not None and muted_until > now)):
            retained.add(identity)
            retained_until[identity] = muted_until if muted_until is not None else now + ALERT_REPEAT_MUTE_MS
        elif not is_active:
            if muted_until is None and was_active:
                muted_until = now + ALERT_REPEAT_MUTE_MS
            if muted_until is not None and muted_until > now:
                retained.add(identity)
                retained_until[identity] = muted_until
    return sorted(retained), retained_until


def _store_alert_state(yellow: list[str], red: list[str], now: int) -> dict[str, Any]:
    yellow_ids = sorted({_alert_identity(text) for text in yellow})[:50]
    red_ids = sorted({_alert_identity(text) for text in red})[:50]
    with _ALERT_STATE_LOCK:
        previous = _alert_state()
        yellow_seq = int(previous.get("yellow_seq") or 0)
        red_seq = int(previous.get("red_seq") or 0)
        if any(text not in (previous.get("yellow") or []) for text in yellow_ids):
            yellow_seq += 1
        if any(text not in (previous.get("red_alerts") or []) for text in red_ids):
            red_seq += 1
        yellow_muted, yellow_muted_until = _retain_muted(
            previous, set(yellow_ids), set(previous.get("yellow") or []),
            "yellow_muted", "yellow_muted_until", now,
        )
        red_muted, red_muted_until = _retain_muted(
            previous, set(red_ids), set(previous.get("red_alerts") or []),
            "red_muted", "red_muted_until", now,
        )
        state = {
            "ts": now,
            "yellow": yellow_ids,
            "yellow_muted": yellow_muted,
            "yellow_muted_until": yellow_muted_until,
            "red": bool(set(red_ids) - set(red_muted)),
            "red_alerts": red_ids,
            "red_muted": red_muted,
            "red_muted_until": red_muted_until,
            "yellow_seq": yellow_seq,
            "red_seq": red_seq,
        }
        redis_store.set(ALERT_STATE_KEY, json.dumps(state))
    return state


def _beep_config(st: State, now: Optional[int] = None) -> dict[str, Any]:
    """Tonvorgaben und unabhaengige optische Dashboard-Meldungen fuer den Ladekoffer."""
    state = _alert_state()
    fresh = (now_ms() if now is None else now) - int(state.get("ts") or 0) <= ALERT_STALE_MS
    settings = st.get("settings", {})
    yellow_muted = set(state.get("yellow_muted") or [])
    yellow_active = bool(set(state.get("yellow") or []) - yellow_muted)
    muted = set(state.get("red_muted") or [])
    local_mute = (1 if "Übertemperatur im Ladekoffer." in muted else 0)
    local_mute |= (2 if "Ladeplatine: Baustein MCP23017 antwortet nicht, Ladestatus unsicher." in muted else 0)
    return {
        "yellow_on": 1 if fresh and yellow_active and settings.get("alert_beep_yellow", "1") == "1" else 0,
        "yellow_seq": int(state.get("yellow_seq") or 0),
        "red_on": 1 if fresh and state.get("red") and settings.get("alert_beep_red", "1") == "1" else 0,
        "red_seq": int(state.get("red_seq") or 0),
        "visual_fresh": 1 if fresh else 0,
        "visual_yellow_on": 1 if fresh and state.get("yellow") else 0,
        "visual_red_on": 1 if fresh and state.get("red_alerts") else 0,
        "local_mute": local_mute,
        "red_ms": _int_setting(st, "alert_red_len_s", 2) * 1000,
        "red_every_ms": _int_setting(st, "alert_red_every_s", 10) * 1000,
    }


@app.post("/api/alert-state")
def api_post_alert_state() -> ResponseReturnValue:
    """Aktualisiert den Alarmzustand aus Serverdaten und liefert die Quittierungen."""
    now = now_ms()
    yellow, red = _system_alert_texts(load_state(), now)
    state = _store_alert_state(yellow, red, now)
    red_muted = set(state["red_muted"])
    yellow_muted = set(state["yellow_muted"])
    yellow_muted_texts = [
        text for text in yellow if _alert_identity(text) in yellow_muted
    ]
    muted_texts = [text for text in red if _alert_identity(text) in red_muted]
    return jsonify({
        "ok": True, "muted": state["red_muted"], "muted_texts": muted_texts,
        "yellow_muted": state["yellow_muted"], "yellow_muted_texts": yellow_muted_texts,
    })


@app.post("/api/alert-state/mute")
def api_mute_alert() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    text = payload.get("alert")
    if not isinstance(text, str) or not text:
        return jsonify({"ok": False, "error": "Ungültige Warnmeldung."}), 400
    level = payload.get("level", "danger")
    if level not in ("warning", "danger"):
        return jsonify({"ok": False, "error": "Ungültige Warnstufe."}), 400
    identity = _alert_identity(text)
    now = now_ms()
    with _ALERT_STATE_LOCK:
        state = _alert_state()
        alerts_key, muted_key = (
            ("yellow", "yellow_muted") if level == "warning" else ("red_alerts", "red_muted")
        )
        alerts = state.get(alerts_key) or []
        if identity not in alerts or now - int(state.get("ts") or 0) > ALERT_STALE_MS:
            return jsonify({"ok": False, "error": "Warnmeldung nicht mehr aktuell."}), 409
        muted = set(state.get(muted_key) or [])
        muted.add(identity)
        state[muted_key] = sorted(muted)
        until_key = "yellow_muted_until" if level == "warning" else "red_muted_until"
        until = state.get(until_key)
        until = until if isinstance(until, dict) else {}
        until[identity] = now + ALERT_REPEAT_MUTE_MS
        state[until_key] = until
        if level == "danger":
            state["red"] = bool(set(alerts) - muted)
        redis_store.set(ALERT_STATE_KEY, json.dumps(state))
    return jsonify({"ok": True, "muted": state[muted_key]})


@app.post("/api/display/acknowledge")
def api_display_acknowledge() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    mac = payload.get("mac")
    if not isinstance(mac, str) or not mac.strip():
        return jsonify({"ok": False, "error": "Taster-MAC fehlt."}), 400
    if _lane_for_mac(load_state(), mac.strip()) != INFO_KEY:
        return jsonify({"ok": False, "error": "Taster ist nicht als Info-Taster zugeordnet."}), 403

    now = now_ms()
    with _ALERT_STATE_LOCK:
        state = _alert_state()
        try:
            fresh = now - int(state.get("ts") or 0) <= ALERT_STALE_MS
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            return jsonify({"ok": True, "acknowledged": 0})

        red = set(state.get("red_alerts") or [])
        yellow = set(state.get("yellow") or [])
        red_muted = set(state.get("red_muted") or [])
        yellow_muted = set(state.get("yellow_muted") or [])
        acknowledged = len(red - red_muted) + len(yellow - yellow_muted)
        state["red_muted"] = sorted(red_muted | red)
        state["yellow_muted"] = sorted(yellow_muted | yellow)
        for key, identities in (("red_muted_until", red), ("yellow_muted_until", yellow)):
            until = state.get(key)
            until = until if isinstance(until, dict) else {}
            until.update({identity: now + ALERT_REPEAT_MUTE_MS for identity in identities})
            state[key] = until
        state["red"] = False
        redis_store.set(ALERT_STATE_KEY, json.dumps(state))
    return jsonify({"ok": True, "acknowledged": acknowledged})


@app.get("/api/charger")
def api_get_charger():
    """Zustand des Ladekoffers mit Statusmeldungen; known=false, solange nie etwas gemeldet wurde."""
    return jsonify(ladekoffer.evaluate(ladekoffer.load(redis_store), now_ms()))


def _taster_log_role(st: State, mac: str) -> str:
    if _is_range_test_taster(st, mac):
        return "Funktest"
    lane = _lane_for_mac(st, mac)
    if lane is not None:
        return {STARTER_KEY: "Starter", FINISH_KEY: "Zieleinlauf", INFO_KEY: "Info"}.get(
            lane, f"Bahn {lane}"
        )
    pending = next(
        (key for key, value in ((st.get("assignments") or {}).get("pending") or {}).items() if value == mac),
        None,
    )
    if pending:
        target = {STARTER_KEY: "Starter", FINISH_KEY: "Zieleinlauf"}.get(str(pending), f"Bahn {pending}")
        return f"Bereitschaft: {target}"
    return "keine Zuordnung"


def _device_log_response(
    snapshot: Optional[dict[str, Any]], filename: str, observations: Optional[dict[str, Any]] = None,
) -> Response:
    if not snapshot:
        return Response(
            "Für dieses Gerät wurden noch keine Diagnose-Logs empfangen. Prüfe, ob die aktuelle Firmware installiert ist.",
            status=404,
            mimetype="text/plain",
        )
    received = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(snapshot.get("received_ts", 0) / 1000))
    device_name = {"taster": "Taster", "charger": "Ladekoffer"}.get(snapshot.get("kind"), "Gerät")
    lines = [
        f"Gerät: {device_name}",
        f"MAC: {snapshot.get('mac', '')}",
        f"Firmware: {snapshot.get('fw') or 'unbekannt'}",
        f"Zuletzt empfangen: {received}",
        f"Geräte-Uptime: {snapshot.get('uptime_s') if snapshot.get('uptime_s') is not None else 'unbekannt'} s",
        "",
    ]
    if snapshot.get("kind") == "taster":
        lines.append("Geräteereignisse (Uhrzeiten anhand der Pi-Empfangszeit geschätzt):")
        lines.append("Abweichungen durch Übertragung, Uhrkorrektur und gerundete Laufzeit möglich.")
        uptime_s = snapshot.get("uptime_s")
        received_ts = snapshot.get("received_ts")
        for entry in snapshot.get("entries", []):
            elapsed_ms = entry["ms"]
            if (isinstance(uptime_s, int) and not isinstance(uptime_s, bool)
                    and 0 <= uptime_s <= 0xFFFFFFFF // 1000
                    and isinstance(received_ts, int) and received_ts > 0
                    and received_ts >= uptime_s * 1000
                    and elapsed_ms <= uptime_s * 1000 + 999):
                estimated = received_ts - uptime_s * 1000 + elapsed_ms
                stamp = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(estimated / 1000))
                lines.append(f"[ca. {stamp}; +{elapsed_ms} ms] {entry['text']}")
            else:
                lines.append(f"[Uhrzeit unbekannt; +{elapsed_ms} ms] {entry['text']}")
        if observations:
            lines.extend(["", "Pi-Beobachtungen (Zeitpunkt der empfangenen Vitaldaten):"])
            if observations.get("role"):
                lines.append(f"Letzte bekannte Rolle laut Pi: {observations['role']}")
            for event in observations.get("events", []):
                stamp = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(event["ts"] / 1000))
                lines.append(f"[{stamp}] {event['text']}")
    else:
        lines.extend(f"[+{entry['ms']} ms] {entry['text']}" for entry in snapshot.get("entries", []))
    body = "\n".join(lines) + "\n"
    return Response(
        body,
        mimetype="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/device-logs/taster/<mac>")
def api_download_taster_logs(mac: str) -> Response:
    snapshot = device_logs.load_snapshot(redis_store, "taster", mac)
    safe_mac = mac.upper().replace(":", "-")
    observations = device_logs.load_observations(redis_store, mac)
    return _device_log_response(snapshot, f"taster-{safe_mac}.log", observations)


@app.get("/api/device-logs/charger")
def api_download_charger_logs() -> Response:
    return _device_log_response(device_logs.load_charger_snapshot(redis_store), "ladekoffer.log")


@app.get("/api/device-logs/pi")
def api_download_pi_logs() -> Response:
    records = _pi_log_handler.snapshot()
    return Response(
        "\n".join(records) + ("\n" if records else "Noch keine Pi-Dienstlogs seit dem letzten Start.\n"),
        mimetype="text/plain",
        headers={"Content-Disposition": 'attachment; filename="pi-stoppuhr.log"'},
    )


VITALS_MAX_POINTS: Final[int] = 1500


@app.get("/api/vitals/longterm")
def api_longterm_vitals():
    try:
        return jsonify({"macs": longterm_vitals.known(redis_store)})
    except redis.exceptions.RedisError:
        logger.exception("Langzeit-Vitaldaten konnten nicht aufgelistet werden")
        return jsonify({"error": "Langzeit-Vitaldaten sind derzeit nicht verfügbar."}), 503


@app.get("/api/vitals/longterm/<mac>")
def api_longterm_vitals_download(mac: str):
    if not device_logs.valid_mac(mac):
        return jsonify({"error": "Ungültige MAC-Adresse"}), 400
    try:
        points = longterm_vitals.history(redis_store, mac)
    except (redis.exceptions.RedisError, ValueError):
        logger.exception("Langzeit-Vitaldaten für %s konnten nicht gelesen werden", mac)
        return jsonify({"error": "Langzeit-Vitaldaten konnten nicht gelesen werden."}), 503
    if not points:
        return jsonify({"error": "Keine Langzeit-Vitaldaten für diese MAC-Adresse vorhanden."}), 404
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Zeit_UTC", "Zeit_ms", "MAC", *longterm_vitals.FIELDS])
    for point in points:
        ts = point["ts"]
        utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts / 1000))
        values = [point.get(field, "") for field in longterm_vitals.FIELDS]
        values = [
            "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
            else value for value in values
        ]
        writer.writerow([utc, ts, mac.upper(), *values])
    filename = f"taster-vitaldaten-{mac.upper().replace(':', '-')}.csv"
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/vitals/longterm/<mac>/points")
def api_longterm_vitals_points(mac: str):
    if not device_logs.valid_mac(mac):
        return jsonify({"error": "Ungültige MAC-Adresse"}), 400
    try:
        since = int(request.args["from"])
        until = int(request.args["to"])
        if since < 0 or until <= since or until - since > 32 * 86400 * 1000:
            raise ValueError("Ungültiger Zeitraum")
    except (KeyError, ValueError):
        return jsonify({"error": "Bitte einen gültigen Zeitraum bis zu 32 Tagen wählen."}), 400
    try:
        points = longterm_vitals.history(redis_store, mac, since, until)
    except (redis.exceptions.RedisError, ValueError):
        logger.exception("Langzeit-Vitaldaten für %s konnten nicht gelesen werden", mac)
        return jsonify({"error": "Langzeit-Vitaldaten konnten nicht gelesen werden."}), 503
    return jsonify({"mac": mac.upper(), "fields": list(longterm_vitals.FIELDS), "points": points})


def _thin(points: list[Any]) -> list[Any]:
    """Dünnt lange Verläufe aus (jeder n-te Punkt), damit die Anzeige bei 48 h schnell bleibt."""
    step = -(-len(points) // VITALS_MAX_POINTS)
    return points if step <= 1 else points[::step] + ([points[-1]] if (len(points) - 1) % step else [])


@app.get("/api/vitals/known")
def api_vitals_known():
    """Taster mit Verlauf (auch nach Wettkampfende, wenn sie nicht mehr angemeldet sind)."""
    hours = min(max(request.args.get("hours", default=KEEP_HOURS_DEFAULT, type=float), 0.1), vitals_history.KEEP_HOURS)
    return jsonify({"tasters": vitals_history.known(redis_store, now_ms() - int(hours * 3600 * 1000))})


@app.get("/api/vitals/history")
def api_vitals_history():
    """Messpunkte [ts, Akku %, Akku V, Temperatur, Feuchte, RSSI] der letzten Stunden."""
    mac = request.args.get("mac", "")
    hours = min(max(request.args.get("hours", default=KEEP_HOURS_DEFAULT, type=float), 0.1), vitals_history.KEEP_HOURS)
    since = now_ms() - int(hours * 3600 * 1000)
    return jsonify({"mac": mac, "fields": list(vitals_history.FIELDS),
                    "points": _thin(vitals_history.history(redis_store, mac, since)),
                    "starts": vitals_history.starts(redis_store, since)})


@app.get("/api/clock-offset/history")
def api_clock_offset_history():
    """Einweg-Differenz zwischen Pi-Empfangszeit und Taster-Zeitstempel."""
    mac = request.args.get("mac", "")
    hours = min(
        max(request.args.get("hours", default=KEEP_HOURS_DEFAULT, type=float), 0.1),
        vitals_history.KEEP_HOURS,
    )
    since = now_ms() - int(hours * 3600 * 1000)
    return jsonify(
        {
            "mac": mac,
            "points": _thin(vitals_history.clock_offset_history(redis_store, mac, since)),
        }
    )


@app.get("/api/vitals/pi")
def api_vitals_pi():
    """Aktueller Zustand und Verlauf der Pis: [ts, CPU-Temperatur, CPU-Last %, Speicher %]."""
    hours = min(max(request.args.get("hours", default=KEEP_HOURS_DEFAULT, type=float), 0.1), vitals_history.KEEP_HOURS)
    since = now_ms() - int(hours * 3600 * 1000)
    data = node_info.cluster_status()
    nodes = []
    for n in [data["self"]] + ([data["peer"]] if data["peer"].get("configured") else []):
        name = _pi_name(n)
        nodes.append({
            "name": name, "reachable": bool(n.get("reachable")), "active": bool(n.get("has_vip")),
            "cpu_temp": n.get("cpu_temp"), "cpu_percent": n.get("cpu_percent"),
            "mem_percent": n.get("mem_percent"), "disk_percent": n.get("disk_percent"),
            "uptime_s": n.get("uptime_s"),
            "points": _thin(vitals_history.history_pi(redis_store, name, since)),
        })
    return jsonify({"fields": list(vitals_history.PI_FIELDS), "nodes": nodes,
                    "starts": vitals_history.starts(redis_store, since),
                    "charger": vitals_history.history_charger(redis_store, since)})


def _pi_name(node: dict[str, Any]) -> str:
    kind = node.get("kind") or ""
    return {"koffer": "Koffer-Pi", "bad": "Bad-Pi"}.get(kind, "Pi")


def _info_pi_names() -> list[str]:
    role = os.environ.get("ROLLE", "").strip().lower()
    own_name = _pi_name({"kind": role})
    peer_name = {"koffer": "Bad-Pi", "bad": "Koffer-Pi"}.get(role)
    if os.environ.get("PEER_IP", "").strip() and peer_name:
        return [own_name, peer_name]
    return [own_name]


def _cache_pi_alert_status(data: dict[str, Any], ts: int) -> None:
    nodes = [data.get("self") or {}]
    peer = data.get("peer") or {}
    if peer.get("configured"):
        nodes.append(peer)
    snapshot = [
        {
            "name": _pi_name(node),
            "reachable": bool(node.get("reachable")),
            "cpu_temp": node.get("cpu_temp"),
            "cpu_percent": node.get("cpu_percent"),
            "mem_percent": node.get("mem_percent"),
            "disk_percent": node.get("disk_percent"),
        }
        for node in nodes
    ]
    with _PI_ALERT_STATUS_LOCK:
        _PI_ALERT_STATUS["ts"] = ts
        _PI_ALERT_STATUS["nodes"] = snapshot


def _record_pi_vitals() -> None:
    """Zeichnet alle 10 s die Werte beider Pis auf; Fehler hier duerfen nie stoeren."""
    while True:
        time.sleep(10)
        try:
            data = node_info.cluster_status()
            ts = now_ms()
            _cache_pi_alert_status(data, ts)
            for n in [data["self"]] + ([data["peer"]] if data["peer"].get("reachable") else []):
                vitals_history.add_pi(redis_store, _pi_name(n), ts, n)
        except Exception:  # noqa: BLE001
            pass


LONGTERM_CAPTURE_INTERVAL_S: Final[int] = 24 * 60 * 60
LONGTERM_RETRY_INTERVAL_S: Final[int] = 5 * 60


def _longterm_vitals_loop(stop: threading.Event) -> None:
    """Sichert beim Dienststart und danach regelmäßig auf dem aktiven Redis-Knoten."""
    while not stop.is_set():
        try:
            if redis_store.info("replication").get("role") != "master":
                delay = LONGTERM_RETRY_INTERVAL_S
            else:
                # Eine zusätzliche Minute Puffer für noch laufende Vitalmeldungen.
                longterm_vitals.capture(redis_store, now_ms() - longterm_vitals.INTERVAL_MS)
                delay = LONGTERM_CAPTURE_INTERVAL_S
        except (redis.exceptions.RedisError, ValueError, TypeError):
            logger.exception("Automatische Übernahme der Langzeit-Vitaldaten fehlgeschlagen")
            delay = LONGTERM_RETRY_INTERVAL_S
        stop.wait(delay)


@app.get("/api/taster")
def api_get_taster():
    st = load_state()
    shutdown_mv = _int_setting(st, "battery_shutdown_mv", 3300)
    tasters = [_taster_with_vitals(t, st.get("vitals", {})) for t in st["tasters"]]
    for taster in tasters:
        taster["battery_shutdown_mv"] = shutdown_mv
        mac = taster.get("mac")
        calibration = (st.get("battery_calibrations") or {}).get(str(mac), {})
        taster["battery_calibration"] = battery_calibration.status(calibration, shutdown_mv)
        taster["battery_remaining_min"] = (
            battery_calibration.estimate_remaining_minutes(
                calibration, taster.get("vbat"), shutdown_mv
            )
            if mac and taster["online"] and shutdown_mv > 0 and taster.get("vbat") is not None
            else None
        )
    return jsonify({"tasters": tasters})


@app.post("/api/taster/battery-calibration")
def api_taster_battery_calibration() -> ResponseReturnValue:
    payload = request.get_json(force=True, silent=True) or {}
    mac = str(payload.get("mac") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if not mac:
        return jsonify({"ok": False, "error": "Taster-MAC fehlt."}), 400
    if action not in {"start", "cancel", "reset"}:
        return jsonify({"ok": False, "error": "Ungültige Kalibrierungsaktion."}), 400

    st = load_state()
    if not any(t.get("mac") == mac for t in st.get("tasters", [])):
        return jsonify({"ok": False, "error": "Taster ist nicht angemeldet."}), 404

    calibrations = st.setdefault("battery_calibrations", {})
    if action == "reset":
        calibrations.pop(mac, None)
        save_state(st)
        return jsonify({"ok": True, "reset": True})

    profile = calibrations.setdefault(mac, {"cycles": []})
    if action == "cancel":
        if not profile.get("active"):
            return jsonify({"ok": False, "error": "Für diesen Taster läuft keine Kalibrierung."}), 409
        battery_calibration.cancel(profile)
        save_state(st)
        shutdown_mv = _int_setting(st, "battery_shutdown_mv", 3300)
        return jsonify({
            "ok": True,
            "battery_calibration": battery_calibration.status(profile, shutdown_mv),
        })

    if profile.get("active"):
        return jsonify({"ok": False, "error": "Für diesen Taster läuft bereits eine Kalibrierung."}), 409
    vital = (st.get("vitals") or {}).get(mac) or {}
    now = now_ms()
    if not vital.get("ts") or now - int(vital["ts"]) > TASTER_ONLINE_TIMEOUT_MS:
        return jsonify({"ok": False, "error": "Taster ist offline."}), 409
    shutdown_mv = _int_setting(st, "battery_shutdown_mv", 3300)
    if not 3000 <= shutdown_mv <= 4200:
        return jsonify({"ok": False, "error": "Für die Kalibrierung muss die Akku-Abschaltung aktiviert sein."}), 409
    voltage = battery_calibration.finite_number(vital.get("vbat"))
    if voltage is None or not 2.5 <= voltage <= 4.5:
        return jsonify({"ok": False, "error": "Keine gültige Akkuspannung verfügbar."}), 409
    battery_calibration.start(profile, now, voltage, shutdown_mv)
    save_state(st)
    return jsonify({
        "ok": True,
        "battery_calibration": battery_calibration.status(profile, shutdown_mv),
    })


@app.post("/api/taster/sleep")
def api_taster_sleep() -> ResponseReturnValue:
    """Einen Taster ausschalten (Schlafmodus). Zur Sicherheit muss sein Buchstabe nochmal eingegeben werden."""
    payload = request.get_json(force=True, silent=True) or {}
    letter = str(payload.get("letter") or "").strip().upper()
    confirm = str(payload.get("confirm") or "").strip().upper()
    if not letter:
        return jsonify({"ok": False, "error": "Kein Taster gewählt."}), 400
    if confirm != letter:
        return jsonify({"ok": False, "error": "Der Buchstabe zur Bestätigung stimmt nicht."}), 400
    st = load_state()
    taster = next((t for t in st["tasters"] if str(t.get("letter") or "").upper() == letter), None)
    if taster is None:
        return jsonify({"ok": False, "error": f"Taster {letter} ist nicht angemeldet."}), 404
    mac = str(taster.get("mac"))
    if _run_in_progress(st) and _taster_has_task(st, mac):
        return jsonify({"ok": False, "error": f"Taster {letter} hat eine Aufgabe und ein Lauf läuft gerade."}), 409
    try:
        grace_s = max(1, int(st.get("settings", {}).get("shutdown_grace_s", "10")))
    except (TypeError, ValueError):
        grace_s = 10
    now = now_ms()
    sleeping = {m: u for m, u in (st.get("sleep_until") or {}).items() if int(u) > now}
    sleeping[mac] = now + grace_s * 1000
    st["sleep_until"] = sleeping
    save_state(st)
    logger.info("Taster %s wird schlafen geschickt", letter)
    return jsonify({"ok": True, "letter": letter, "grace_s": grace_s})


@app.post("/api/taster")
def api_post_taster():
    """Register einen Taster"""
    st = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    mac = payload.get("mac")
    if not mac:
        return jsonify({"ok": False, "error": "missing mac"}), 400
    name = payload.get("name")
    if not name:
        return jsonify({"ok": False, "error": "missing name"}), 400
    entry: Taster = {
        "mac": str(mac).strip(),
        "name": str(name),
        "ts": int(payload.get("ts", now_ms())),
        "stopwatch_ms": payload.get("stopwatch_ms"),
    }
    if isinstance(payload.get("fw"), str):
        entry["fw"] = payload["fw"][:24]
    try:
        mode_protocol = int(payload.get("mode_protocol", 0))
    except (TypeError, ValueError):
        mode_protocol = 0
    if mode_protocol > 0:
        entry["mode_protocol"] = mode_protocol
    # Bekannte MAC: Eintrag aktualisieren statt zu duplizieren
    for existing in st["tasters"]:
        if existing.get("mac") == entry["mac"]:
            existing["name"] = entry["name"]
            existing["ts"] = entry["ts"]
            if "fw" in entry:
                existing["fw"] = entry["fw"]
            if "mode_protocol" in entry:
                existing["mode_protocol"] = entry["mode_protocol"]
            entry = existing
            break
    else:
        st["tasters"].append(entry)

    # Buchstaben in der Reihenfolge der Anmeldung vergeben (A-L, bleibt dauerhaft erhalten)
    shutdown_active = now_ms() < int(st.get("shutdown_until_ms", 0) or 0)
    if not shutdown_active and not entry.get("letter"):
        used = {t.get("letter") for t in st["tasters"]}
        entry["letter"] = next((c for c in TASTER_LETTERS if c not in used), None)

    save_state(st)
    return jsonify({"ok": True, "taster": entry})


@app.get("/api/startcards")
def api_get_startcards() -> ResponseReturnValue:
    state = _active_state(load_state())
    startcards = state.get("startcards", {})
    return jsonify(
        {
            **startcards,
            "rows": startcards.get("rows", []),
            "max_lane": startcards.get("max_lane", 0),
            "runs": startcards.get("runs", []),
            "error": startcards.get("last_error"),
        }
    )


@app.post("/api/startcards/reload")
def api_reload_startcards() -> tuple[ResponseReturnValue, int]:
    state = load_state()

    payload = request.get_json(force=True, silent=True) or {}
    settings = state.get("settings", {})
    base_url = str(
        payload.get("base_url", settings.get("startcards_base_url", "")) or ""
    ).strip()
    suffix = str(payload.get("suffix", settings.get("startcards_suffix", "")) or "").strip()
    if not base_url:
        state["startcards"]["last_error"] = "base_url_missing"
        save_state(state)
        return jsonify({"ok": False, "error": "base_url_missing"}), 400

    if not suffix:
        state["startcards"]["last_error"] = "suffix_missing"
        save_state(state)
        return jsonify({"ok": False, "error": "suffix_missing"}), 400
    settings["startcards_base_url"] = base_url
    settings["startcards_suffix"] = suffix
    state["settings"] = settings
    save_state(state)

    # Normalisierung: '192.168.x.x:8082' -> 'http://192.168.x.x:8082'
    if not re.match(r"^https?://", base_url, re.IGNORECASE):
        base_url = "http://" + base_url

    # URL zusammensetzen
    try:
        # ensure suffix begins with /
        if not suffix.startswith("/"):
            suffix = "/" + suffix
        url = base_url.rstrip("/") + suffix
    except Exception:
        url = base_url.rstrip("/") + suffix

    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"stoppuhr/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()

        # Encoding-Erkennung (wichtig fÃ¼r Umlaute in Namen)
        text_csv = None
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                text_csv = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue

        if text_csv is None:
            text_csv = raw.decode("latin-1", errors="replace")

        # CSV Verarbeitung mit Semikolon als Trenner
        f = io.StringIO(text_csv.strip())

        # 2. Use DictReader with semicolon delimiter
        reader = csv.DictReader(f, delimiter=";", quotechar='"')

        startcards = []
        runs = set()
        startcards_per_run = defaultdict(list)
        max_lane = 0

        for startcard in reader:
            # Clean startcard
            clean_startcard = {
                str(k).strip(): str(v).strip() for k, v in startcard.items() if k is not None
            }
            if not any(clean_startcard.values()):
                continue

            startcards.append(clean_startcard)
            # Determine the run number
            lauf = clean_startcard.get("Lauf")
            if lauf:
                runs.add(int(lauf))
                startcards_per_run[str(lauf)].append(clean_startcard)
            # Determine the highest lane number
            bahn = clean_startcard.get("Bahn")
            try:
                if bahn:
                    b_int = int(float(bahn))
                    if b_int > max_lane:
                        max_lane = b_int
            except (ValueError, TypeError):
                pass

        runs_sorted = sorted(list(runs), key=lambda x: int(x) if str(x).isdigit() else str(x))

        # 6. Update the global state
        fetch_ts = now_ms()
        state["startcards"].update(
            {
                "rows": startcards,
                # "startcards_per_run": startcards_per_run,
                "row_count": len(startcards),
                "last_fetch_ts": fetch_ts,
                "last_error": None,
                "source_url": url,
                "max_lane": max_lane,
                "runs": runs_sorted,
                "loaded": True,
            }
        )
        state["startcards_per_run"] = startcards_per_run
        if state.get("operating_mode") == MODE_DEMO:
            state["mode_session_id"] = uuid.uuid4().hex
            state["demo_data"] = _new_demo_data(state)
            state["demo_data"]["session_id"] = state["mode_session_id"]
        save_state(state)

        return jsonify(
            {
                "ok": True,
                "row_count": len(startcards),
                "rows": startcards,
                "startcards_per_run": startcards_per_run,
                "source_url": url,
                "max_lane": max_lane,
                "runs": runs_sorted,
                "last_fetch_ts": state["startcards"]["last_fetch_ts"],
            }
        ), 200
    except Exception as e:
        state["startcards"]["last_error"] = f"{type(e).__name__}: {e}"
        state["startcards"]["last_fetch_ts"] = int(time.time() * 1000)
        state["startcards"]["source_url"] = url
        save_state(state)
        return jsonify(
            {"ok": False, "error": state["startcards"]["last_error"], "source_url": url}
        ), 500


OTA_KEY: Final[str] = "OTA_TARGET"
OTA_CONFIRM_TEXT: Final[str] = "UPDATE"


def _competition_started(st: State) -> bool:
    """True, sobald im Wettkampf irgendein Lauf gestartet wurde."""
    return any(bool((p or {}).get(STARTER_KEY)) for p in (st.get("triggers_per_run") or {}).values())


def _load_ota() -> Optional[dict[str, Any]]:
    try:
        raw = redis_store.get(OTA_KEY)
    except redis.RedisError:  # Anzeige und Trigger duerfen nie am Update-Zustand haengen
        return None
    return json.loads(raw) if raw else None


def _taster_has_task(st: State, mac: str) -> bool:
    """True, wenn der Taster eine Wettkampfrolle hat oder dafuer vorgemerkt ist."""
    assignments = st.get("assignments") or {}
    mapping = assignments.get("mapping") or {}
    pending = assignments.get("pending") or {}
    return any(value == mac and role != INFO_KEY for role, value in mapping.items()) or any(
        value == mac and role != INFO_KEY for role, value in pending.items()
    )


def _ota_hold_ms(st: State) -> int:
    """Restzeit in ms, in der der Ladekoffer alle Startkontakte fuer das Taster-Update eingeschaltet halten soll."""
    target = _load_ota()
    hold_s = _int_setting(st, "charger_ota_hold_s", 300)
    if not target or hold_s <= 0:
        return 0
    fws = {m: (st.get("vitals") or {}).get(m, {}).get("fw") for m in target.get("macs", [])}
    failed = {m for m, s in (target.get("status") or {}).items() if s.get("state") == "failed"}
    if all(fw == target["tag"] or m in failed for m, fw in fws.items()):
        return 0
    return max(0, int(target.get("ts") or 0) + hold_s * 1000 - now_ms())


def _ota_offer_for(st: State, mac: str) -> dict[str, Any]:
    """Firmware-Angebot fuer einen Taster (Felder von /api/display); leer, wenn keins ansteht."""
    target = _load_ota()
    if not target or not mac or mac not in target.get("macs", []):
        return {}
    if _taster_has_task(st, mac):
        return {}
    if (target.get("status") or {}).get(mac, {}).get("state") == "failed":
        return {}
    fw = ((st.get("vitals") or {}).get(mac) or {}).get("fw")
    if fw == target["tag"] or _run_in_progress(st):
        return {}
    return {"ota_version": target["tag"], "ota_md5": target["md5"], "ota_size": target["size"]}


def _load_wifi_cfg() -> Optional[dict[str, Any]]:
    try:
        return wifi_config.load(redis_store)
    except redis.RedisError:
        return None


def _wifi_offer_for(st: State, mac: str) -> dict[str, Any]:
    """Neue WLAN-Daten nur an bekannte Taster, bis sie den Empfang bestaetigt haben."""
    if not mac or not any(t.get("mac") == mac for t in st.get("tasters", [])):
        return {}
    return wifi_config.offer_for(_load_wifi_cfg(), (st.get("vitals") or {}).get(mac))


@app.get("/api/wifi-config")
def api_wifi_config_get():
    cfg = _load_wifi_cfg()
    st = load_state()
    cluster = node_info.cluster_status()
    pis = [n for n in (cluster.get("self"), cluster.get("peer")) if n and n.get("reachable")]
    out: dict[str, Any] = {
        "configured": cfg is not None,
        "confirm_text": OTA_CONFIRM_TEXT,
        "competition_started": _competition_started(st),
        "run_in_progress": _run_in_progress(st),
        "pis": [
            {"hostname": n.get("hostname"), "kind": n.get("kind"), "applied_ver": n.get("wifi_applied_ver", 0)}
            for n in pis
        ],
    }
    if cfg:
        out.update({
            "version": cfg["version"],
            "ssid1": cfg["wifi1"]["ssid"],
            "ssid2": cfg["wifi2"]["ssid"],
            "force": bool(cfg.get("force")),
            "tasters": wifi_config.taster_status(cfg, st, now_ms()),
        })
    return jsonify(out)


@app.post("/api/wifi-config")
def api_wifi_config_set():
    """Neue WLAN-Daten speichern. Taster holen sie ab; die Pis stellen erst danach um."""
    body = request.get_json(silent=True) or {}
    st = load_state()
    if _run_in_progress(st):
        return jsonify({"ok": False, "error": "Ein Lauf laeuft gerade"}), 409
    if _competition_started(st) and str(body.get("confirm", "")) != OTA_CONFIRM_TEXT:
        return jsonify({"ok": False, "error": "locked", "confirm_text": OTA_CONFIRM_TEXT}), 409
    old = _load_wifi_cfg() or {}
    nets: list[dict[str, str]] = []
    for idx in (1, 2):
        ssid = str(body.get(f"ssid{idx}", "")).strip()
        psk = str(body.get(f"psk{idx}", "")) or (old.get(f"wifi{idx}") or {}).get("psk", "")
        problem = wifi_config.validate_ssid(ssid) or wifi_config.validate_psk(psk)
        if problem:
            return jsonify({"ok": False, "error": f"{'Koffer' if idx == 1 else 'Bad'}-WLAN: {problem}"}), 400
        nets.append({"ssid": ssid, "psk": psk})
    if nets[0]["ssid"] == nets[1]["ssid"]:
        return jsonify({"ok": False, "error": "Koffer- und Bad-WLAN brauchen verschiedene Namen"}), 400
    if old and (old["wifi1"], old["wifi2"]) == (nets[0], nets[1]):
        return jsonify({"ok": False, "error": "Keine Aenderung"}), 400
    try:
        cfg = wifi_config.save(redis_store, nets[0], nets[1])
    except redis.ReadOnlyError:
        return jsonify({"ok": False, "error": "Dieser Pi ist gerade nur Kopie (Redis schreibgeschÃ¼tzt)"}), 503
    logger.warning("Neue WLAN-Daten gespeichert (Fassung %s)", cfg["version"])
    return jsonify({"ok": True, "version": cfg["version"]})


@app.post("/api/wifi-config/force")
def api_wifi_config_force():
    """Pis sofort umstellen, auch wenn nicht alle Taster bestaetigt haben."""
    if _run_in_progress(load_state()):
        return jsonify({"ok": False, "error": "Ein Lauf laeuft gerade"}), 409
    if not _load_wifi_cfg():
        return jsonify({"ok": False, "error": "Keine WLAN-Daten gespeichert"}), 400
    wifi_config.set_force(redis_store)
    return jsonify({"ok": True})


@app.get("/api/node-names")
def api_node_names_get():
    """Namen der beiden Pis und der gemeinsamen Adresse samt Stand der Umstellung je Pi."""
    try:
        cfg = node_names.load(redis_store)
    except redis.RedisError:
        cfg = None
    names = node_names.effective(cfg)
    cluster = node_info.cluster_status()
    pis = [n for n in (cluster.get("self"), cluster.get("peer")) if n and n.get("reachable")]
    return jsonify({
        "names": names,
        "defaults": node_names.DEFAULTS,
        "configured": cfg is not None,
        "version": (cfg or {}).get("version", 0),
        "two_pi": bool(cluster.get("two_pi")),
        "own_kind": (cluster.get("self") or {}).get("kind", ""),
        "pis": [
            {"hostname": n.get("hostname"), "kind": n.get("kind"), "applied_ver": n.get("names_applied_ver", 0)}
            for n in pis
        ],
    })


@app.post("/api/node-names")
def api_node_names_set():
    """Neue Namen speichern; jeder Pi stellt sich innerhalb weniger Sekunden um."""
    body = request.get_json(silent=True) or {}
    names = node_names.normalize(body)
    problem = node_names.validate(names)
    if problem:
        return jsonify({"ok": False, "error": problem}), 400
    try:
        old = node_names.load(redis_store)
        if node_names.effective(old) == names and old:
            return jsonify({"ok": False, "error": "Keine Aenderung"}), 400
        cfg = node_names.save(redis_store, names)
    except redis.ReadOnlyError:
        return jsonify({"ok": False, "error": "Dieser Pi ist gerade nur Kopie (Redis schreibgeschützt)"}), 503
    logger.warning("Neue Pi-Namen gespeichert (Fassung %s)", cfg["version"])
    return jsonify({"ok": True, "version": cfg["version"]})


@app.get("/api/firmware/releases")
def api_firmware_releases():
    """Verfuegbare Firmware-Versionen (GitHub, sonst nur lokal gespeicherte) und Stand der Verteilung."""
    st = load_state()
    cached = firmware_store.cached_tags()
    error = None
    releases: list[dict[str, Any]] = []
    try:
        releases = firmware_store.list_releases_cached()
        releases = [dict(r) for r in releases]
    except Exception as exc:  # Netzwerk, JSON, Rate-Limit
        error = f"GitHub nicht erreichbar: {exc}"
        releases = [{"tag": t, "published": None, "size": None} for t in cached]
    for r in releases:
        r["cached"] = r["tag"] in cached
        r.pop("url", None)
    tasters = []
    for t in st.get("tasters", []):
        info = _taster_with_vitals(t, st.get("vitals") or {})
        tasters.append({k: info.get(k) for k in ("mac", "name", "letter", "fw", "online", "battery")})
    target = _load_ota()
    return jsonify(
        {
            "releases": releases,
            "error": error,
            "tasters": tasters,
            "target": target,
            "competition_started": _competition_started(st),
            "run_in_progress": _run_in_progress(st),
            "confirm_text": OTA_CONFIRM_TEXT,
        }
    )


@app.post("/api/firmware/deploy")
def api_firmware_deploy():
    """Gewaehlte Version laden und allen Tastern anbieten, die gerade online sind."""
    body = request.get_json(silent=True) or {}
    tag = str(body.get("tag", ""))
    if firmware_store.parse_tag(tag) is None:
        return jsonify({"ok": False, "error": "Ungueltige Version"}), 400
    st = load_state()
    if _competition_started(st) and str(body.get("confirm", "")) != OTA_CONFIRM_TEXT:
        return jsonify({"ok": False, "error": "locked", "confirm_text": OTA_CONFIRM_TEXT}), 409
    info = firmware_store.file_info(tag)
    if info is None:
        try:
            release = next((r for r in firmware_store.list_releases() if r["tag"] == tag), None)
            if release is None:
                return jsonify({"ok": False, "error": "Version nicht gefunden"}), 404
            info = firmware_store.download(tag, release["url"])
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Download fehlgeschlagen: {exc}"}), 502
    macs = [
        t["mac"]
        for t in (_taster_with_vitals(t, st.get("vitals") or {}) for t in st.get("tasters", []))
        if t.get("online") and t.get("fw") != tag and not _taster_has_task(st, t["mac"])
    ]
    target = {"tag": tag, "md5": info["md5"], "size": info["size"], "macs": macs, "status": {}, "ts": now_ms()}
    redis_store.set(OTA_KEY, json.dumps(target))
    logger.info("Firmware %s fuer %d Taster freigegeben", tag, len(macs))
    return jsonify({"ok": True, "target": target})


@app.post("/api/firmware/cancel")
def api_firmware_cancel():
    redis_store.delete(OTA_KEY)
    return jsonify({"ok": True})


@app.get("/api/firmware/download")
def api_firmware_download():
    """Firmware-Datei fuer einen Taster, dem ein Update angeboten wurde."""
    st = load_state()
    mac = request.args.get("mac", "").strip()
    if not _ota_offer_for(st, mac):
        abort(404)
    target = _load_ota()
    path = firmware_store.cached_file(target["tag"]) if target else None
    if path is None:
        abort(404)
    return send_file(path, mimetype="application/octet-stream", conditional=False)


@app.post("/api/ota-status")
def api_ota_status():
    """Fehlermeldung eines Tasters zum Update (Erfolg zeigt sich an der neuen Version)."""
    body = request.get_json(silent=True) or {}
    mac = str(body.get("mac", "")).strip()
    target = _load_ota()
    if not target or mac not in target.get("macs", []):
        return jsonify({"ok": True})
    if not body.get("ok", False):
        target.setdefault("status", {})[mac] = {"state": "failed", "msg": str(body.get("msg", ""))[:60]}
        redis_store.set(OTA_KEY, json.dumps(target))
        logger.warning("Firmware-Update von %s fehlgeschlagen: %s", mac, body.get("msg"))
    return jsonify({"ok": True})


def _local_sd_backup_call(
    path: str, payload: Optional[dict[str, Any]] = None
) -> tuple[dict[str, Any], int]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    outbound = urllib.request.Request(
        f"http://127.0.0.1:{node_info.NODE_PORT}{path}",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(outbound, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            return data, response.status
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {"error": f"SD-Backup-Dienst antwortete mit HTTP {exc.code}."}
        return data, exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"error": f"SD-Backup-Dienst nicht erreichbar: {exc}"}, 503
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {"error": f"Ungültige Antwort des SD-Backup-Dienstes: {exc}"}, 502


@app.get("/api/sd-backup/status")
def api_sd_backup_status() -> ResponseReturnValue:
    if request.args.get("target") == "peer":
        try:
            return jsonify(node_info.peer_call("/sd-backup/status", timeout=10))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 503
    data, status_code = _local_sd_backup_call("/sd-backup/status")
    return jsonify(data), status_code


@app.post("/api/sd-backup/start")
def api_sd_backup_start() -> ResponseReturnValue:
    if _run_in_progress(load_state()):
        return jsonify({
            "ok": False,
            "error": "Während eines laufenden Laufs kann kein SD-Backup starten.",
        }), 409
    payload = request.get_json(silent=True)
    if payload is None:
        if request.content_length:
            return jsonify({"ok": False, "error": "Ungültige Anfrage."}), 400
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Ungültige Anfrage."}), 400
    target_id = str(payload.get("target_id") or "")
    confirmation = str(payload.get("confirmation") or "")
    if request.args.get("target") == "peer":
        try:
            data = node_info.peer_call(
                "/sd-backup/start",
                {"target_id": target_id, "confirmation": confirmation},
                timeout=10,
            )
        except RuntimeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 503
        return jsonify(data), 202
    data, status_code = _local_sd_backup_call(
        "/sd-backup/start",
        {"target_id": target_id, "confirmation": confirmation},
    )
    return jsonify(data), status_code


@app.get("/api/pi-update/releases")
def api_pi_update_releases():
    """Verfuegbare Software-Versionen (Git-Tags) dieses Pi oder (target=peer) des Partner-Pi."""
    st = load_state()
    base = {
        "version": APP_VERSION,
        "competition_started": _competition_started(st),
        "run_in_progress": _run_in_progress(st),
        "confirm_text": OTA_CONFIRM_TEXT,
    }
    if request.args.get("target") == "peer":
        try:
            data = node_info.peer_call("/pi-tags", timeout=40)
        except RuntimeError as exc:
            return jsonify({**base, "version": None, "supported": False, "tags": [], "error": str(exc), "current": {}})
        return jsonify({
            **base, "version": None, "supported": bool(data.get("supported")), "tags": data.get("tags", []),
            "error": data.get("error"), "current": data.get("current") or {},
        })
    if not pi_update.available():
        return jsonify({**base, "supported": False, "tags": [], "error": "Kein Git-Checkout", "current": {}})
    try:
        tags, error = pi_update.list_tags()
    except Exception as exc:
        tags, error = [], str(exc)
    return jsonify({**base, "supported": True, "tags": tags, "error": error, "current": pi_update.current()})


@app.post("/api/pi-update/deploy")
def api_pi_update_deploy():
    """Auf die gewaehlte Version wechseln und den Dienst neu starten (systemd startet ihn wieder).

    Mit target=peer wird der Partner-Pi umgestellt (ueber dessen Knoten-Dienst, Port 2000)."""
    body = request.get_json(silent=True) or {}
    tag = str(body.get("tag", ""))
    peer = body.get("target") == "peer"
    if pi_update.parse_tag(tag) is None:
        return jsonify({"ok": False, "error": "Ungueltige Version"}), 400
    if not peer and not pi_update.available():
        return jsonify({"ok": False, "error": "Kein Git-Checkout"}), 400
    st = load_state()
    if _run_in_progress(st):
        return jsonify({"ok": False, "error": "Ein Lauf laeuft gerade"}), 409
    if _competition_started(st) and str(body.get("confirm", "")) != OTA_CONFIRM_TEXT:
        return jsonify({"ok": False, "error": "locked", "confirm_text": OTA_CONFIRM_TEXT}), 409
    if not peer:
        backup_status, backup_http = _local_sd_backup_call("/sd-backup/status")
        if backup_http != 200:
            return jsonify({
                "ok": False,
                "error": backup_status.get("error", "Backup-Status kann nicht sicher geprüft werden."),
            }), 503
        if backup_status.get("job", {}).get("state") == "running":
            return jsonify({"ok": False, "error": "Während eines SD-Karten-Backups ist ein Pi-Update gesperrt."}), 409
        if backup_status.get("update_in_progress"):
            return jsonify({"ok": False, "error": "Ein Pi-Update läuft bereits."}), 409
    if peer:
        try:
            result = node_info.peer_call("/pi-update", {"tag": tag}, timeout=300)
        except RuntimeError as exc:
            logger.error("Pi-Update des Partners auf %s fehlgeschlagen: %s", tag, exc)
            return jsonify({"ok": False, "error": str(exc)}), 500
        logger.warning("Partner-Pi auf %s gewechselt", tag)
        return jsonify({"ok": True, "tag": tag, "commit": result.get("commit"), "restarting": False, "peer": True})
    try:
        commit = pi_update.switch_to(tag)
    except Exception as exc:
        logger.error("Pi-Update auf %s fehlgeschlagen: %s", tag, exc)
        return jsonify({"ok": False, "error": f"Wechsel fehlgeschlagen: {exc}"}), 500
    logger.warning("Pi-Software auf %s (%s) gewechselt, Neustart", tag, commit)
    # Antwort erst ausliefern, dann beenden; systemd (Restart=always) startet den Dienst neu
    threading.Timer(1.0, os._exit, args=(0,)).start()
    return jsonify({"ok": True, "tag": tag, "commit": commit, "restarting": True})


@app.get("/api/cluster-status")
def api_cluster_status():
    """Zustand beider Pis (Zwei-Pi-Betrieb) inkl. Taster je WLAN."""
    st = load_state()
    per_wifi: dict[str, int] = defaultdict(int)
    for t in st.get("tasters", []):
        v = (st.get("vitals") or {}).get(t.get("mac")) or {}
        online = bool(v.get("ts")) and now_ms() - int(v["ts"]) <= TASTER_ONLINE_TIMEOUT_MS
        if online:
            per_wifi[v.get("ssid") or "unbekannt"] += 1
    data = node_info.cluster_status()
    data["tasters_per_wifi"] = dict(per_wifi)
    data["version"] = APP_VERSION
    return jsonify(data)


@app.get("/api/system-status")
def api_system_status():
    hostname = socket.gethostname()
    loadavg = os.getloadavg()
    cores = os.cpu_count()

    cpu_percent = psutil.cpu_percent(interval=None)

    virtual_mem = psutil.virtual_memory()
    mem = {
        "total": virtual_mem.total,
        "used": virtual_mem.used,
        "free": virtual_mem.available,
        "percent": virtual_mem.percent,
    }

    disk_usage = psutil.disk_usage("/")
    disk = {
        "total": disk_usage.total,
        "used": disk_usage.used,
        "free": disk_usage.free,
        "percent": disk_usage.percent,
    }

    return jsonify(
        {
            "hostname": hostname,
            "load_avg": [
                float(loadavg[0] / cores),
                float(loadavg[1] / cores),
                float(loadavg[2] / cores),
            ],
            "cores": cores,
            "cpu_percent": cpu_percent,
            "mem": mem,
            "disk": disk,
            "services": {"stoppuhr": "active"},
        }
    )


@app.get("/api/network-status")
def api_network_status():
    # Get default gateway
    default_gateway = None
    try:
        with open("/proc/net/route") as fh:
            for line in fh:
                fields = line.strip().split()
                if len(fields) > 3 and fields[1] == "00000000" and int(fields[3], 16) & 2:
                    default_gateway = socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
                    break
    except Exception:
        pass

    # Get DNS servers
    dns_servers = []
    try:
        with open("/etc/resolv.conf") as f:
            for line in f:
                if line.startswith("nameserver"):
                    parts = line.split()
                    if len(parts) > 1:
                        dns_servers.append(parts[1])
    except Exception:
        pass

    # Get interfaces
    interfaces = {}
    net_addrs = psutil.net_if_addrs()
    net_stats = psutil.net_if_stats()
    for ifn in net_addrs:
        addrs = net_addrs[ifn]
        stats = net_stats.get(ifn)
        mac = None
        ipv4 = None
        ipv6 = None
        state = None
        if stats:
            state = "up" if stats.isup else "down"
        for addr in addrs:
            if addr.family == psutil.AF_LINK:
                mac = addr.address
            elif addr.family == socket.AF_INET and not ipv4:
                if addr.netmask:
                    mask_bits = bin(int.from_bytes(socket.inet_aton(addr.netmask), "big")).count(
                        "1"
                    )
                    ipv4 = f"{addr.address}/{mask_bits}"
            elif addr.family == socket.AF_INET6 and not ipv6:
                if addr.netmask:
                    mask_bytes = socket.inet_pton(socket.AF_INET6, addr.netmask)
                    mask_bits = int.from_bytes(mask_bytes, "big").bit_count()
                    ipv6 = f"{addr.address}/{mask_bits}"
        interfaces[ifn] = {
            "mac": mac,
            "state": state,
            "ipv4": ipv4,
            "ipv6": ipv6,
        }

    return jsonify(
        {
            "default_gateway": default_gateway,
            "dns_servers": dns_servers,
            "interfaces": interfaces,
        }
    )


def _lane_for_mac(st: State, mac: str) -> Optional[str]:
    """
    Returns lane key ('1'..'N' or 'starter') for a given MAC based on current assignments.

    Args:
        st: Current state dictionary.
        mac: MAC address to look up.

    Returns:
        Lane key if found, otherwise None.
    """
    mapping = (st.get("assignments", {}) or {}).get("mapping", {}) or {}

    mac_norm = str(mac).strip()
    for lane_key, mapped_mac in mapping.items():
        if mapped_mac == mac_norm:
            return str(lane_key)
    return None


def _record_finish_press(
    st: State,
    run_key: str,
    mac: str,
    ts: int,
    trigger_id: Any = None,
    *,
    manual: bool = False,
    persist: bool = True,
) -> ResponseReturnValue:
    """Sammelt einen Druck des Zieleinlauf-Tasters; ohne gestarteten Lauf wird er ignoriert."""
    presses = (st.get("triggers_per_run") or {}).get(run_key) or {}
    starter = presses.get(STARTER_KEY)
    if not starter:
        return jsonify({"ok": True, "ignored": True, "reason": "not_started"})
    if ts <= int(starter["ts"]):
        return jsonify({"ok": True, "ignored": True, "reason": "before_start"})
    collected = st.setdefault("finish_per_run", {}).setdefault(run_key, [])
    if (
        not manual
        and collected
        and any(abs(ts - int(p["ts"])) < finish_module.DEBOUNCE_MS for p in collected)
    ):
        return jsonify({"ok": True, "ignored": True, "reason": "debounce"})
    press = {"ts": ts, "mac": mac}
    if isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        press["trigger_id"] = trigger_id
    collected.append(press)
    if persist:
        save_state(st)
    return jsonify({"ok": True, "finish": True, "index": len(collected) - 1, "run_key": run_key})


def _late_finish_candidates(st: State, ts: int, mac: str) -> list[dict[str, Any]]:
    candidates = []
    for key, presses in (st.get("triggers_per_run") or {}).items():
        start = (presses or {}).get(STARTER_KEY)
        if _parse_attempt_key(key) is not None and start and ts > int(start["ts"]):
            duplicate = any(
                press.get("mac") == mac and press.get("ts") == ts
                for press in (st.get("finish_per_run") or {}).get(key) or []
            )
            candidates.append(
                {"run_key": key, "time_ms": ts - int(start["ts"]), "duplicate": duplicate}
            )
    return candidates


def _finish_or_review(
    st: State,
    run_key: str,
    mac: str,
    ts: int,
    trigger_id: Any,
    *,
    persist: bool = True,
) -> ResponseReturnValue:
    start = ((st.get("triggers_per_run") or {}).get(run_key) or {}).get(STARTER_KEY)
    if start and ts <= int(start["ts"]) and _late_finish_candidates(st, ts, mac):
        _defer_press(
            st, mac, ts, trigger_id, lane=FINISH_KEY, reason="late_finish_candidate"
        )
        save_state(st)
        return jsonify({"ok": True, "deferred": True, "reason": "late_finish_candidate"})
    return _record_finish_press(st, run_key, mac, ts, trigger_id, persist=persist)


@app.post("/api/finish/resolve")
def api_resolve_finish() -> ResponseReturnValue:
    st = _active_state(load_state())
    payload = request.get_json(force=True, silent=True) or {}
    item_id = payload.get("id")
    run_key = payload.get("run_key")
    action = payload.get("action", "assign")
    note = payload.get("note", "")
    if (
        not isinstance(item_id, str)
        or action not in ("assign", "duplicate", "park")
        or (
            action in ("assign", "duplicate")
            and (not isinstance(run_key, str) or _parse_attempt_key(run_key) is None)
        )
        or (
            action == "park"
            and (run_key is not None or not isinstance(note, str))
        )
    ):
        return jsonify({"ok": False, "error": "Ungueltige Zuordnung."}), 400
    pending = st.get("unresolved_finish_presses") or []
    item = next((p for p in pending if p.get("id") == item_id), None)
    if item is None:
        receipt = (st.get("finish_resolution_receipts") or {}).get(item_id)
        if (
            receipt and receipt["run_key"] == run_key and receipt["action"] == action
            and (action != "park" or receipt.get("note") == note.strip())
        ):
            return jsonify({"ok": True, **receipt})
        if receipt:
            return jsonify(
                {"ok": False, "error": "Druck wurde bereits einem anderen Lauf zugeordnet."}
            ), 409
        return jsonify({"ok": False, "error": "Zieleinlaufdruck nicht gefunden."}), 404
    if action == "park":
        if note is not None and len(note) > 500:
            return jsonify({"ok": False, "error": "Begruendung ist zu lang."}), 400
        st["unresolved_finish_presses"] = [p for p in pending if p["id"] != item["id"]]
        receipt: dict[str, Any] = {
            "run_key": None, "index": None, "action": action, "mac": item["mac"],
            "ts": item["ts"], "trigger_id": item.get("trigger_id"), "note": note.strip(),
            "reviewed_ts": now_ms(), "park_token": uuid.uuid4().hex,
        }
        if item.get("review_history"):
            receipt["review_history"] = item["review_history"]
        st.setdefault("finish_resolution_receipts", {})[item_id] = receipt
        save_state(st)
        logger.warning("Zieleinlaufdruck manuell unbewertet dokumentiert: id=%s", item_id)
        return jsonify({"ok": True, **receipt})
    start = ((st.get("triggers_per_run") or {}).get(run_key) or {}).get(STARTER_KEY)
    if not start or int(item["ts"]) <= int(start["ts"]):
        return jsonify(
            {"ok": False, "error": "Der Druck liegt nicht nach dem Start dieses Laufs."}
        ), 400
    existing = (st.get("finish_per_run") or {}).get(run_key) or []
    duplicate_index = next(
        (
            i
            for i, press in enumerate(existing)
            if press.get("mac") == item["mac"] and press.get("ts") == item["ts"]
        ),
        None,
    )
    if action == "duplicate" and duplicate_index is None:
        return jsonify(
            {"ok": False, "error": "Kein identischer Zieleinlaufdruck in diesem Lauf vorhanden."}
        ), 400
    st["unresolved_finish_presses"] = [p for p in pending if p["id"] != item["id"]]
    index = duplicate_index if action == "duplicate" else len(existing)
    receipt = {
        "run_key": run_key,
        "index": index,
        "action": action,
        "mac": item["mac"],
        "ts": item["ts"],
        "trigger_id": item.get("trigger_id"),
    }
    if item.get("review_history"):
        receipt["review_history"] = item["review_history"]
    st.setdefault("finish_resolution_receipts", {})[item_id] = receipt
    if action == "duplicate":
        save_state(st)
        logger.warning(
            "Verspaeteter Zieleinlaufdruck manuell als Duplikat von Lauf %s bestaetigt", run_key
        )
        return jsonify({"ok": True, **receipt})
    response = app.make_response(
        _record_finish_press(
            st, run_key, item["mac"], int(item["ts"]), item.get("trigger_id"), manual=True
        )
    )
    data = response.get_json(silent=True) or {}
    if not data.get("finish"):
        return jsonify(
            {
                "ok": False,
                "error": "Zieleinlaufdruck konnte nicht zugeordnet werden.",
            }
        ), 409
    logger.warning("Verspaeteter Zieleinlaufdruck manuell Lauf %s zugeordnet", run_key)
    return response


def _finish_info(st: State, run_key: str) -> Optional[dict[str, Any]]:
    """Zieleinlauf-Zeiten eines Versuchs samt Zuordnung zu den Bahnen (None ohne Druecke)."""
    collected = (st.get("finish_per_run") or {}).get(run_key) or []
    presses = (st.get("triggers_per_run") or {}).get(run_key) or {}
    starter = presses.get(STARTER_KEY)
    if not collected or not starter:
        return None
    starter_ts = int(starter["ts"])
    times = finish_module.finish_times(starter_ts, collected)
    manual = dict(((st.get("finish_assign") or {}).get(run_key) or {}))
    lane_times = {
        str(lane): int(p["ts"]) - starter_ts
        for lane, p in presses.items()
        if lane != STARTER_KEY and p and p.get("src") != FINISH_KEY
    }
    matches = finish_module.match(
        lane_times, times, manual, (st.get("finish_parked") or {}).get(run_key) or []
    )
    return {
        "times_ms": times,
        "matches": matches,
        "unassigned": finish_module.unassigned(times, matches),
    }


@app.post("/api/finish/assign")
def api_post_finish_assign():
    """
    Ordnet einen Zieleinlauf-Druck haendlich einer Bahn zu (index), hebt die Zuordnung der Bahn auf
    (index = null) oder parkt den Druck (lane = "park"). Eine Bahn, die schon eine Zeit hat, gibt diese
    dabei in den Parkplatz ab.

    Nur zum Vergleichen: die Bahnzeit des Laufs aendert sich dadurch nicht (siehe /api/finish/transfer).
    Payload: { "run_key": "3", "lane": "2" | "park", "index": 0 | null }
    """
    st = _active_state(load_state())
    payload = request.get_json(force=True, silent=True) or {}
    run_key = str(payload.get("run_key") or "")
    lane = str(payload.get("lane") or "")
    index = payload.get("index")
    if not run_key or not (lane.isdigit() or lane == "park"):
        return jsonify({"ok": False, "error": "missing run_key or lane"}), 400
    collected = (st.get("finish_per_run") or {}).get(run_key) or []
    manual = st.setdefault("finish_assign", {}).setdefault(run_key, {})
    parked = st.setdefault("finish_parked", {}).setdefault(run_key, [])
    valid_index = isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(collected)

    if lane == "park" or index is None:
        if lane == "park":
            if not valid_index:
                return jsonify({"ok": False, "error": "invalid index"}), 400
            for other, value in list(manual.items()):
                if value == index:
                    del manual[other]
            if index not in parked:
                parked.append(index)
        else:
            # Zuordnung der Bahn aufheben: Zeit parken, damit sie nicht gleich wieder automatisch greift
            info = _finish_info(st, run_key)
            current = ((info or {}).get("matches") or {}).get(lane)
            manual.pop(lane, None)
            if current and current["index"] not in parked:
                parked.append(current["index"])
    else:
        if not valid_index:
            return jsonify({"ok": False, "error": "invalid index"}), 400
        info = _finish_info(st, run_key)
        displaced = ((info or {}).get("matches") or {}).get(lane)
        for other, value in list(manual.items()):
            if value == index:
                del manual[other]
        if index in parked:
            parked.remove(index)
        if displaced and displaced["index"] != index and displaced["index"] not in parked:
            parked.append(displaced["index"])
        manual[lane] = index
    save_state(st)
    return jsonify({"ok": True})


@app.post("/api/finish/transfer")
def api_post_finish_transfer():
    """
    Uebertraegt die Zieleinlauf-Zeiten eines Versuchs als NEUE Laufversion (z. B. 5/2, beim naechsten Mal 5/3).

    Bahnen mit zugeordneter Zieleinlauf-Zeit bekommen diese, alle anderen Bahnen ihre normal gestoppte Zeit.
    Die Version geht in die Ergebnisdatei fuer JAuswertung; die Bahnzeiten des Versuchs bleiben unveraendert.
    Payload: { "run_key", "undo": true (= zuletzt uebertragene Version zuruecknehmen) }
    """
    st = _active_state(load_state())
    payload = request.get_json(force=True, silent=True) or {}
    run_key = str(payload.get("run_key") or "")
    parsed = _parse_attempt_key(run_key)
    if parsed is None:
        return jsonify({"ok": False, "error": "missing run_key"}), 400
    adopted_all = st.setdefault("finish_adopted", {})
    versions = _adopted_versions(st, run_key)
    adopted_all[run_key] = versions

    if payload.get("undo"):
        if versions:
            versions.pop()
    else:
        info = _finish_info(st, run_key)
        matches = (info or {}).get("matches") or {}
        if not matches:
            return jsonify({"ok": False, "error": "Keine Zieleinlauf-Zeit einer Bahn zugeordnet."}), 400
        presses = (st.get("triggers_per_run") or {}).get(run_key) or {}
        starter_ts = int(presses[STARTER_KEY]["ts"])
        lanes = {
            str(lane): int(p["ts"]) - starter_ts
            for lane, p in presses.items()
            if lane != STARTER_KEY and p
        }
        for lane, m in matches.items():
            lanes[lane] = info["times_ms"][m["index"]]
        versions.append({"attempt": _next_attempt(st, parsed[0]), "lanes": lanes, "assigned": sorted(matches)})
    if not versions:
        adopted_all.pop(run_key, None)
    save_state(st)
    _write_heats_xml(st)
    return jsonify({"ok": True, "label": _attempt_key(parsed[0], versions[-1]["attempt"]) if versions else None})


PRESS_REVIEW_MAX_COUNT: Final[int] = 200


def _defer_press(
    st: State,
    mac: str,
    raw_ts: Any,
    trigger_id: Any = None,
    *,
    lane: Optional[str] = None,
    reason: Optional[str] = None,
) -> None:
    """Speichert einen verspäteten oder vorzeitig zugestellten Druck nur für das Archiv."""
    kept = list(st.get("deferred_presses") or [])
    item = {"mac": mac, "ts": raw_ts, "recv": now_ms(), "deferred_id": uuid.uuid4().hex}
    if lane is None:
        lane = _lane_for_mac(st, mac)
    if lane is not None:
        item["lane"] = lane
    if reason is not None:
        item["reason"] = reason
    if isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        item["trigger_id"] = trigger_id
    kept.append(item)
    st["deferred_presses"] = kept


def _remember_starter_event(
    st: State,
    payload: dict[str, Any],
    run_key: str,
    response: dict[str, Any],
) -> None:
    mac, trigger_id, ts = payload.get("mac"), payload.get("trigger_id"), payload.get("ts")
    if isinstance(mac, str) and isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        st.setdefault("starter_trigger_receipts", {})[mac] = {
            "trigger_id": trigger_id,
            "ts": ts,
            "run_key": run_key,
            "response": response,
        }


def _ignored_press(
    st: State, payload: dict[str, Any], reason: str, run_key: str
) -> ResponseReturnValue:
    response = {"ok": True, "ignored": True, "reason": reason}
    mac, trigger_id = payload.get("mac"), payload.get("trigger_id")
    if isinstance(mac, str) and isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        st.setdefault("ignored_trigger_receipts", {}).setdefault(mac, {})[trigger_id] = {
            "ts": payload.get("ts"),
            "response": response,
        }
        if _lane_for_mac(st, mac) == STARTER_KEY:
            _remember_starter_event(st, payload, run_key, response)
        save_state(st)
    return jsonify(response)


def _passive_press_archive(st: State, item: dict[str, Any], reason: str) -> ResponseReturnValue:
    _defer_press(
        st,
        str(item["mac"]),
        item["ts"],
        item.get("trigger_id"),
        lane=item.get("lane"),
        reason=reason,
    )
    save_state(st)
    logger.info(
        "Verspaeteter Tastendruck passiv archiviert: mac=%r ts=%s rolle=%r grund=%s",
        item["mac"], item["ts"], item.get("lane"), reason,
    )
    return jsonify({"ok": True, "deferred": True, "reason": reason})


def _lane_review_candidates(st: State, ts: int) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for key, presses in (st.get("triggers_per_run") or {}).items():
        parsed = _parse_attempt_key(key)
        start = (presses or {}).get(STARTER_KEY)
        if not parsed or not start or ts <= int(start["ts"]):
            continue
        lanes = [
            str(card["Bahn"])
            for card in (st.get("startcards_per_run") or {}).get(str(parsed[0]), [])
            if card.get("Bahn") is not None and not presses.get(str(card["Bahn"]))
        ]
        candidates.append({"run_key": key, "time_ms": ts - int(start["ts"]), "lanes": lanes})
    return candidates


def _review_start_context(st: State, ts: int) -> dict[str, list[dict[str, Any]]]:
    starts = []
    for key, presses in (st.get("triggers_per_run") or {}).items():
        start = (presses or {}).get(STARTER_KEY)
        if _parse_attempt_key(key) is not None and start and isinstance(start.get("ts"), int):
            starts.append({"run_key": key, "ts": start["ts"]})
    before = [start for start in starts if start["ts"] <= ts]
    after = [start for start in starts if start["ts"] > ts]
    before_ts = max((start["ts"] for start in before), default=None)
    after_ts = min((start["ts"] for start in after), default=None)
    return {
        "before": [start for start in before if start["ts"] == before_ts],
        "after": [start for start in after if start["ts"] == after_ts],
    }


@app.post("/api/deferred/review")
def api_review_deferred() -> ResponseReturnValue:
    return jsonify({
        "ok": False,
        "error": "Vorgemerkte Druecke bleiben unbewertet und werden nur archiviert.",
    }), 410


@app.post("/api/lane-review/resolve")
def api_resolve_lane_review() -> ResponseReturnValue:
    st = _active_state(load_state())
    payload = request.get_json(force=True, silent=True) or {}
    item_id = payload.get("id")
    action = payload.get("action")
    if not isinstance(item_id, str) or action not in ("assign", "finish", "park"):
        return jsonify({"ok": False, "error": "Ungueltige Klaerung."}), 400
    note = payload.get("note", "")
    if not isinstance(note, str) or len(note) > 500 or (action != "park" and not note.strip()):
        return jsonify(
            {"ok": False, "error": "Begruendung fuer die Zuordnung angeben (maximal 500 Zeichen)."}
        ), 400
    pending = st.get("unresolved_lane_presses") or []
    item = next((p for p in pending if p.get("id") == item_id), None)
    if item is None:
        previous = next(
            (p for p in st.get("reviewed_lane_presses") or [] if p.get("id") == item_id), None
        )
        if (
            previous
            and previous.get("note") == note.strip()
            and all(previous.get(k) == payload.get(k) for k in ("action", "run_key", "lane"))
        ):
            if previous.get("action") in ("assign", "finish"):
                _write_heats_xml(st)
            return jsonify({"ok": True, "reviewed": True})
        return jsonify(
            {"ok": False, "error": "Druck nicht gefunden oder bereits anders geklaert."}
        ), 409
    run_key = payload.get("run_key")
    lane = payload.get("lane")
    if action in ("assign", "finish"):
        if not isinstance(run_key, str):
            return jsonify({"ok": False, "error": "Lauf auswaehlen."}), 400
        candidate = next(
            (c for c in _lane_review_candidates(st, int(item["ts"])) if c["run_key"] == run_key),
            None,
        )
        if (action == "finish" and lane is not None) or candidate is None or (
            action == "assign" and (not isinstance(lane, str) or lane not in candidate["lanes"])
        ):
            return jsonify({"ok": False, "error": "Lauf oder freie Bahn ist ungueltig."}), 400
    elif run_key is not None or lane is not None:
        return jsonify(
            {"ok": False, "error": "Unbewerteter Druck darf keinen Lauf und keine Bahn erhalten."}
        ), 400
    reviewed = {
        **item,
        "action": action,
        "run_key": run_key,
        "lane": lane,
        "note": note.strip(),
        "reviewed_ts": now_ms(),
    }
    if action == "park":
        reviewed["park_token"] = uuid.uuid4().hex
    st["unresolved_lane_presses"] = [p for p in pending if p["id"] != item_id]
    st.setdefault("reviewed_lane_presses", []).append(reviewed)
    if action == "assign":
        press: PressEvent = {"mac": item["mac"], "ts": int(item["ts"])}
        if item.get("trigger_id"):
            press["trigger_id"] = item["trigger_id"]
        st["triggers_per_run"][run_key][lane] = press
        current_key = _attempt_key(int(st["current_run"]), int(st.get("current_attempt") or 1))
        if current_key == run_key and st.get("run_finished_ts") is None:
            cards = (st.get("startcards_per_run") or {}).get(str(st["current_run"]), [])
            lanes = [str(c["Bahn"]) for c in cards]
            mapping = (st.get("assignments") or {}).get("mapping") or {}
            expected = [n for n in lanes if mapping.get(n)] or lanes
            if expected and all(st["triggers_per_run"][run_key].get(n) for n in expected):
                st["run_finished_ts"] = now_ms()
                st.setdefault("run_done_event_ts", {})[run_key] = max(
                    int(p["ts"])
                    for lane_key, p in st["triggers_per_run"][run_key].items()
                    if lane_key != STARTER_KEY and p
                )
        save_state(st)
        _write_heats_xml(st)
    elif action == "finish":
        response = _record_finish_press(
            st,
            run_key,
            item["mac"],
            int(item["ts"]),
            item.get("trigger_id"),
            manual=True,
            persist=False,
        )
        current_key = _attempt_key(int(st["current_run"]), int(st.get("current_attempt") or 1))
        completed = False
        if (
            run_key == current_key
            and st.get("run_finished_ts") is None
            and str(st.get("settings", {}).get("starter_is_finish", "0")) == "1"
        ):
            needed = len((st.get("startcards_per_run") or {}).get(str(st["current_run"]), []))
            collected = (st.get("finish_per_run") or {}).get(run_key) or []
            if needed and len(collected) >= needed:
                st["run_finished_ts"] = now_ms()
                st.setdefault("run_done_event_ts", {})[run_key] = max(
                    int(p["ts"]) for p in collected
                )
                completed = True
        save_state(st)
        if completed:
            _write_heats_xml(st)
        logger.warning(
            "Druck manuell dem Zieleinlauf von Lauf %s zugeordnet: id=%s", run_key, item_id
        )
        return response
    else:
        save_state(st)
    logger.warning(
        "Bahndruck manuell geklaert: id=%s aktion=%s lauf=%s bahn=%s",
        item_id,
        action,
        run_key,
        lane,
    )
    return jsonify({"ok": True, "reviewed": True})


@app.post("/api/press-review/reopen")
def api_reopen_press_review() -> ResponseReturnValue:
    st = _active_state(load_state())
    payload = request.get_json(force=True, silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Ungueltige Anfrage."}), 400
    kind, item_id, token = payload.get("kind"), payload.get("id"), payload.get("park_token")
    if kind not in ("lane", "finish") or not isinstance(item_id, str) or (
        token is not None and not isinstance(token, str)
    ):
        return jsonify({"ok": False, "error": "Ungueltige Anfrage."}), 400

    if kind == "lane":
        pending = st.get("unresolved_lane_presses") or []
        record = next(
            (p for p in st.get("reviewed_lane_presses") or [] if p.get("id") == item_id), None
        )
    else:
        pending = st.get("unresolved_finish_presses") or []
        record = (st.get("finish_resolution_receipts") or {}).get(item_id)
    if record is None:
        item = next((p for p in pending if p.get("id") == item_id), None)
        history = item.get("review_history") if item else None
        if history and history[-1].get("park_token") == token:
            return jsonify({"ok": True})
        return jsonify({"ok": False, "error": "Druck nicht gefunden oder bereits geklaert."}), 409
    if record.get("action") != "park" or record.get("park_token") != token:
        return jsonify({"ok": False, "error": "Der dokumentierte Druck hat sich geaendert."}), 409
    if len(pending) >= PRESS_REVIEW_MAX_COUNT:
        return jsonify({
            "ok": False, "error": "Zu viele offene Druecke. Bitte zuerst andere klaeren.",
        }), 409

    history = list(record.get("review_history") or [])
    history.append({
        "action": "park", "note": record.get("note", ""),
        "reviewed_ts": record.get("reviewed_ts"), "park_token": record.get("park_token"),
    })
    if kind == "lane":
        restored = {
            key: value for key, value in record.items()
            if key not in ("action", "run_key", "lane", "note", "reviewed_ts", "park_token")
        }
        restored["review_history"] = history
        st["reviewed_lane_presses"] = [
            p for p in st.get("reviewed_lane_presses") or [] if p.get("id") != item_id
        ]
        st.setdefault("unresolved_lane_presses", []).append(restored)
    else:
        finish: UnresolvedFinish = {
            "id": item_id, "mac": record["mac"], "ts": record["ts"], "review_history": history,
        }
        if record.get("trigger_id"):
            finish["trigger_id"] = record["trigger_id"]
        del st["finish_resolution_receipts"][item_id]
        st.setdefault("unresolved_finish_presses", []).append(finish)
    save_state(st)
    logger.warning("Unbewerteten Druck erneut zur Pruefung geoeffnet: art=%s id=%s", kind, item_id)
    return jsonify({"ok": True})


@app.post("/api/replay/resume")
def api_resume_replay() -> ResponseReturnValue:
    st = _active_state(load_state())
    st["replay_pending_run"] = None
    save_state(st)
    return jsonify({"ok": True, "passive": True})


def _handle_trigger(st: State, payload: dict[str, Any]):
    """
    Records a taster press for the CURRENT run.

    Payload:
      { "mac": "AA:BB:...", "ts": 123(optional) }

    Response:
      { ok: true, press: {ts, run, mac} }
    """
    _maybe_advance_run(st)

    mac = payload.get("mac")
    # Testbetrieb: Taster-Druck ohne echten Taster fuer eine Bahn/den Starter ausloesen
    test_lane = payload.get("test_lane")
    if not mac and test_lane is None:
        return jsonify({"ok": False, "error": "missing mac"}), 400

    current_run = st.get("current_run")
    if current_run is None or str(current_run).strip() == "":
        return jsonify({"ok": False, "error": "no current_run selected"}), 400

    current_attempt = int(st.get("current_attempt") or 1)
    current_key = _attempt_key(int(current_run), current_attempt)
    ts_val = int(payload.get("ts", now_ms()))

    if test_lane is not None:
        mac_norm = "test"
        lane = str(test_lane)
        ts_val = now_ms()
    else:
        mac_norm = str(mac).strip()
        if _is_range_test_taster(st, mac_norm):
            return jsonify({"ok": True, "ignored": True, "reason": "range_test"})
        lane = _lane_for_mac(st, mac_norm)
    if lane is None:
        swapped = _try_pending_swap(st, mac_norm)
        if swapped == "waiting":
            return jsonify({"ok": True, "ignored": True, "reason": "swap_waiting_for_run_end"})
        if swapped is not None:
            save_state(st)
            return jsonify({"ok": True, "swapped": True, "lane": swapped})
        return jsonify({"ok": False, "error": f"no lane found for mac {mac_norm}"}), 400
    if lane == INFO_KEY:
        return jsonify({"ok": False, "error": "Info-Taster können keine Tastendrücke auslösen."}), 409

    if lane == STARTER_KEY:
        previous = (st.get("triggers_per_run") or {}).get(current_key, {}).get(STARTER_KEY)
        if previous and previous.get("mac") == mac_norm and int(previous["ts"]) == ts_val:
            return jsonify({
                "ok": True,
                "press": {
                    **previous, "run": current_run, "attempt": current_attempt,
                    "run_key": current_key, "lane": STARTER_KEY,
                },
            })

    if lane == FINISH_KEY:
        started = (st.get("triggers_per_run") or {}).get(current_key, {}).get(STARTER_KEY)
        if not started and test_lane is None and payload.get("ts") is not None:
            _defer_press(
                st, mac_norm, ts_val, payload.get("trigger_id"),
                lane=lane, reason="run_not_started",
            )
            save_state(st)
            return jsonify({"ok": True, "deferred": True, "reason": "run_not_started"})
        return _finish_or_review(st, current_key, mac_norm, ts_val, payload.get("trigger_id"))

    # Kombirolle Starter/Zieleinlauf: der erste Druck startet, jeder weitere ist ein Zieleinlauf-Druck
    # (auch kurz nach dem Lauf-Ende, damit der letzte Anschlag nicht den naechsten Lauf startet)
    if lane == STARTER_KEY and str(st.get("settings", {}).get("starter_is_finish", "0")) == "1":
        started = (st.get("triggers_per_run") or {}).get(current_key, {}).get(STARTER_KEY)
        done_ts = st.get("run_finished_ts")
        # Nach Pi-Ausfall kommen Druecke gebuendelt an: zaehlt der Zeitstempel, nicht die Ankunft
        done_event = (st.get("run_done_event_ts") or {}).get(current_key)
        if done_event is not None:
            recently_done = ts_val - int(done_event) < STARTER_FINISH_GRACE_MS
        else:
            recently_done = done_ts is not None and now_ms() - int(done_ts) < STARTER_FINISH_GRACE_MS
        if started and (done_ts is None or recently_done):
            resp = app.make_response(_finish_or_review(
                st, current_key, mac_norm, ts_val, payload.get("trigger_id"), persist=False,
            ))
            finish_data = resp.get_json(silent=True) or {}
            # Alle Uhren gestoppt (so viele Zieleinlauf-Druecke wie Bahnen): Lauf ist beendet
            needed = len((st.get("startcards_per_run") or {}).get(str(current_run), []))
            collected = (st.get("finish_per_run") or {}).get(current_key) or []
            if st.get("run_finished_ts") is None and needed and len(collected) >= needed:
                st["run_finished_ts"] = now_ms()
                st.setdefault("run_done_event_ts", {})[current_key] = max(
                    int(p["ts"]) for p in collected
                )
            if finish_data.get("finish"):
                _remember_starter_event(st, payload, current_key, finish_data)
                save_state(st)
            if finish_data.get("finish") and st.get("run_finished_ts") is not None:
                _write_heats_xml(st)
            return resp

    if lane == STARTER_KEY:
        locked_until = int(st.get("start_locked_until_ms", 0) or 0)
        if now_ms() < locked_until:
            remaining_ms = locked_until - now_ms()
            return jsonify(
                {
                    "ok": False,
                    "error": "Start nach Abbruch noch gesperrt.",
                    "lockout_remaining_s": (remaining_ms + 999) // 1000,
                }
            ), 423

    # Starter-Druck nach abgeschlossenem Lauf startet sofort den naechsten Lauf
    if lane == STARTER_KEY and st.get("run_finished_ts") is not None:
        old_presses = (st.get("triggers_per_run") or {}).get(current_key) or {}
        late = {
            k: p for k, p in old_presses.items()
            if k != STARTER_KEY and p and int(p["ts"]) > ts_val
        }
        started_ts = (old_presses.get(STARTER_KEY) or {}).get("ts")
        if late and started_ts is not None and ts_val - int(started_ts) >= STARTER_STOP_MIN_MS:
            # Der Lauf wirkte nur komplett, weil Stopps des naechsten Laufs vorab eintrafen:
            # dieser Druck ist das Lauf-Ende, die spaeten Stopps gehoeren zum naechsten Lauf
            for late_lane, late_press in late.items():
                raw_ts = int(late_press["ts"])
                old_presses[late_lane] = None
                _defer_press(
                    st, late_press["mac"], raw_ts, late_press.get("trigger_id"),
                    lane=late_lane, reason="next_run_not_started",
                )
            st["triggers_per_run"][current_key] = old_presses
            stopped = set(st.get("stopped_by_starter") or [])
            stopped.add(current_key)
            st["stopped_by_starter"] = sorted(stopped)
            st.setdefault("starter_stop_ts", {})[current_key] = ts_val
            st.setdefault("run_done_event_ts", {})[current_key] = ts_val
            stop_response = {"ok": True, "stopped": True, "run_key": current_key}
            _remember_starter_event(st, payload, current_key, stop_response)
            st.setdefault("starter_stop_events", {})[current_key] = {
                "mac": mac_norm, "ts": ts_val, "trigger_id": payload.get("trigger_id"),
            }
            save_state(st)
            return jsonify(stop_response)
        _advance_run(st)
        current_run = st["current_run"]
        current_attempt = int(st.get("current_attempt") or 1)
        current_key = _attempt_key(int(current_run), current_attempt)

    cards_per_run = st.get("startcards_per_run") or {}
    lanes_in_run = [v["Bahn"] for v in cards_per_run.get(str(current_run), [])]
    triggers_per_run = st.get("triggers_per_run") or {}
    triggers_per_run.setdefault(current_key, {})
    if lane != STARTER_KEY and test_lane is None and lane not in lanes_in_run:
        started = triggers_per_run[current_key].get(STARTER_KEY)
        if payload.get("ts") is not None and (
            st.get("run_finished_ts") is not None or not started
        ):
            reason = "next_run_not_started" if started else "run_not_started"
            _defer_press(
                st, mac_norm, ts_val, payload.get("trigger_id"), lane=lane, reason=reason,
            )
            save_state(st)
            return jsonify({"ok": True, "deferred": True, "reason": reason})
        if started and ts_val < int(started["ts"]) - START_DEVIATION_WINDOW_MS:
            for key, presses in triggers_per_run.items():
                previous = _parse_attempt_key(key)
                previous_start = (presses or {}).get(STARTER_KEY)
                if key == current_key or not previous or not previous_start:
                    continue
                previous_cards = cards_per_run.get(str(previous[0])) or []
                if int(previous_start["ts"]) < ts_val and (
                    not previous_cards or any(str(card.get("Bahn")) == lane for card in previous_cards)
                ):
                    return _passive_press_archive(st, {
                        "mac": mac_norm, "ts": ts_val, "lane": lane,
                        "trigger_id": payload.get("trigger_id"),
                    }, "before_current_start")
        if started and lanes_in_run:
            return _ignored_press(st, payload, "empty_lane", current_key)
        return _passive_press_archive(st, {
            "mac": mac_norm, "ts": ts_val, "lane": lane,
            "trigger_id": payload.get("trigger_id"),
        }, "lane_not_in_run")
    # Zweiter Starter-Druck bei laufender Uhr: Lauf beenden (Bahnen ohne Zeit bleiben leer)
    first_start = triggers_per_run[current_key].get(STARTER_KEY) if lane == STARTER_KEY else None
    if first_start:
        if ts_val - int(first_start["ts"]) < STARTER_STOP_MIN_MS:
            return _ignored_press(st, payload, "double_press_too_fast", current_key)
        stopped = set(st.get("stopped_by_starter") or [])
        stopped.add(current_key)
        st["stopped_by_starter"] = sorted(stopped)
        st.setdefault("starter_stop_ts", {})[current_key] = ts_val
        st.setdefault("run_done_event_ts", {})[current_key] = ts_val
        st["run_finished_ts"] = now_ms()
        # Bahn-Stopps nach dem Lauf-Ende (nach Pi-Ausfall vor dem Starter-Stopp eingetroffen)
        # gehoeren zum naechsten Lauf
        for late_lane, late_press in list(triggers_per_run[current_key].items()):
            if late_lane == STARTER_KEY or not late_press or int(late_press["ts"]) <= ts_val:
                continue
            raw_ts = int(late_press["ts"])
            triggers_per_run[current_key][late_lane] = None
            _defer_press(
                st, late_press["mac"], raw_ts, late_press.get("trigger_id"),
                lane=late_lane, reason="next_run_not_started",
            )
        st["triggers_per_run"] = triggers_per_run
        stop_response = {"ok": True, "stopped": True, "run_key": current_key}
        _remember_starter_event(st, payload, current_key, stop_response)
        st.setdefault("starter_stop_events", {})[current_key] = {
            "mac": mac_norm, "ts": ts_val, "trigger_id": payload.get("trigger_id"),
        }
        save_state(st)
        _write_heats_xml(st)
        logger.info(f"Run {current_key} stopped by second starter press")
        return jsonify(stop_response)
    triggers_per_run[current_key].setdefault(lane, None)
    # Abort press if the run has not been started yet.
    if lane != STARTER_KEY and not any(
        p == STARTER_KEY for p in triggers_per_run[current_key].keys()
    ):
        # Kurz vor dem Start gemerkt, damit die Startabweichung spaeter berechnet werden kann
        if lane in lanes_in_run:
            if test_lane is None and payload.get("ts") is not None:
                _defer_press(
                    st, mac_norm, int(payload["ts"]), payload.get("trigger_id"),
                    lane=lane, reason="run_not_started",
                )
                save_state(st)
                return jsonify({"ok": True, "deferred": True, "reason": "run_not_started"})
            pre = st.setdefault("prestart_presses", {}).setdefault(current_key, {})
            pre[lane] = ts_val
            save_state(st)
        return jsonify({"ok": False, "error": "Run has not started yet."}), 400
    # Druck gehoert zu einem spaeteren Lauf, dessen Start noch nicht eingetroffen ist
    if lane != STARTER_KEY and test_lane is None and lane in lanes_in_run and st.get("run_finished_ts") is not None:
        stop_ts = (st.get("starter_stop_ts") or {}).get(current_key)
        if triggers_per_run[current_key].get(lane) or (stop_ts is not None and ts_val > int(stop_ts)):
            _defer_press(
                st, mac_norm, int(payload.get("ts", ts_val)), payload.get("trigger_id"),
                lane=lane, reason="next_run_not_started",
            )
            save_state(st)
            return jsonify({"ok": True, "deferred": True, "reason": "next_run_not_started"})
    # Stopp-Sperre: Bahn-Signale kurz nach dem Start werden ignoriert (z. B. Fehlausloesungen)
    if lane != STARTER_KEY:
        starter_press = triggers_per_run[current_key].get(STARTER_KEY)
        lockout_ms = _stop_lockout_ms(st)
        if starter_press and ts_val < int(starter_press["ts"]):
            if ts_val >= int(starter_press["ts"]) - START_DEVIATION_WINDOW_MS:
                dev = st.setdefault("start_deviation", {}).setdefault(current_key, {})
                dev.setdefault(lane, ts_val - int(starter_press["ts"]))
                if not (isinstance(payload.get("mac"), str)
                        and isinstance(payload.get("trigger_id"), str)
                        and 0 < len(payload["trigger_id"]) <= 64):
                    save_state(st)
                return _ignored_press(st, payload, "start_deviation", current_key)
            if any(
                p.get(STARTER_KEY) and int(p[STARTER_KEY]["ts"]) < ts_val
                for key, p in (st.get("triggers_per_run") or {}).items() if key != current_key
            ):
                return _passive_press_archive(st, {
                    "mac": mac_norm, "ts": ts_val, "lane": lane,
                    "trigger_id": payload.get("trigger_id"),
                }, "before_current_start")
        if starter_press and ts_val < int(starter_press["ts"]) - START_DEVIATION_WINDOW_MS:
            return _ignored_press(st, payload, "before_start", current_key)
        if starter_press and ts_val - int(starter_press["ts"]) < lockout_ms:
            logger.info(f"Stop signal of lane {lane} ignored (lockout {lockout_ms} ms)")
            if lane in lanes_in_run:
                dev = st.setdefault("start_deviation", {}).setdefault(current_key, {})
                dev.setdefault(lane, ts_val - int(starter_press["ts"]))
                if not (isinstance(payload.get("mac"), str)
                        and isinstance(payload.get("trigger_id"), str)
                        and 0 < len(payload["trigger_id"]) <= 64):
                    save_state(st)
            return _ignored_press(st, payload, "stop_lockout", current_key)
    # Abort double press
    if triggers_per_run[current_key][lane]:
        first_ts = int(triggers_per_run[current_key][lane]["ts"])
        if lane != STARTER_KEY and test_lane is None and payload.get("ts") is not None \
                and ts_val - first_ts > START_DEVIATION_WINDOW_MS:
            # Zweiter Druck dieser Bahn viel spaeter: gehoert zum naechsten Lauf, dessen Starter-Stopp/Start fehlt noch
            _defer_press(
                st, mac_norm, int(payload["ts"]), payload.get("trigger_id"),
                lane=lane, reason="next_run_not_started",
            )
            save_state(st)
            return jsonify({"ok": True, "deferred": True, "reason": "next_run_not_started"})
        return jsonify({"ok": False, "error": "Double press detected."}), 400
    # Reject lanes which are not in the current run, except STARTER
    if lane != STARTER_KEY and lane not in lanes_in_run:
        logger.warning("Tastendruck abgelehnt: Bahn %r nicht in Lauf %s", lane, current_key)
        abort(400, description=f"Lane {lane} is not in the current run.")
    press: PressEvent = {
        "ts": ts_val,
        "mac": mac_norm,
    }
    trigger_id = payload.get("trigger_id")
    if isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        press["trigger_id"] = trigger_id

    triggers_per_run[current_key][lane] = press
    st["triggers_per_run"] = triggers_per_run
    if lane == STARTER_KEY:
        # Bahntaster, die kurz vor dem Start gedrueckt wurden: negative Abweichung
        pre = (st.get("prestart_presses") or {}).pop(current_key, None) or {}
        for pre_lane, pre_ts in pre.items():
            if 0 < ts_val - int(pre_ts) <= START_DEVIATION_WINDOW_MS:
                dev = st.setdefault("start_deviation", {}).setdefault(current_key, {})
                dev.setdefault(pre_lane, int(pre_ts) - ts_val)
        for item in sorted(st.get("deferred_presses") or [], key=lambda press: int(press["ts"])):
            pre_lane = str(item.get("lane") or "")
            pre_ts = int(item["ts"])
            if pre_lane in lanes_in_run and 0 < ts_val - pre_ts <= START_DEVIATION_WINDOW_MS:
                dev = st.setdefault("start_deviation", {}).setdefault(current_key, {})
                dev.setdefault(pre_lane, pre_ts - ts_val)
        _remember_starter_event(st, payload, current_key, {"ok": True, "press": {
            **press, "run": current_run, "attempt": current_attempt,
            "run_key": current_key, "lane": STARTER_KEY,
        }})
    # Check, if for all lanes presses have been received (Bahnen ohne Taster werden nicht erwartet)
    mapping = (st.get("assignments") or {}).get("mapping") or {}
    expected = [l for l in lanes_in_run if mapping.get(l)] or lanes_in_run
    completed = bool(expected) and all(triggers_per_run[current_key].get(lane) for lane in expected)
    if completed:
        logger.info(f"All lanes have been pressed in run {current_key}")
        # Nach der eingestellten Wartezeit in den naechsten Lauf wechseln
        st["run_finished_ts"] = now_ms()
        st.setdefault("run_done_event_ts", {})[current_key] = max(
            int(p["ts"])
            for lane_key, p in triggers_per_run[current_key].items()
            if lane_key != STARTER_KEY and p
        )
    save_state(st)
    if lane == STARTER_KEY and st.get("_demo_root") is None:
        vitals_history.add_start(redis_store, ts_val, current_key)
    if completed:
        _write_heats_xml(st)
    return jsonify(
        {
            "ok": True,
            "press": {
                **press,
                "run": current_run,
                "attempt": current_attempt,
                "run_key": current_key,
                "lane": lane,
            },
        }
    )


@app.post("/api/triggers")
def api_post_triggers():
    root = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    event_mode = payload.get("mode")
    event_session = payload.get("mode_session_id")
    current_mode = root.get("operating_mode", MODE_OFFICIAL)
    current_session = str(root.get("mode_session_id") or "")

    if current_mode == MODE_DEMO:
        if event_mode not in (None, MODE_DEMO) or (
            event_session is not None and event_session != current_session
        ):
            logger.info(
                "Demo-Tastendruck isoliert: mac=%r event_mode=%r event_session=%r",
                str(payload.get("mac") or "")[:32], event_mode, str(event_session or "")[:40],
            )
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = _demo_state_view(root)
    else:
        if event_mode not in (None, MODE_OFFICIAL) or (
            event_session is not None and event_session != current_session
        ) or (
            root.get("mode_protocol_enforced")
            and (event_mode != MODE_OFFICIAL or event_session != current_session)
        ):
            logger.info(
                "Veralteter Demo-Tastendruck isoliert: mac=%r event_mode=%r event_session=%r",
                str(payload.get("mac") or "")[:32], event_mode, str(event_session or "")[:40],
            )
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = root

    mac = payload.get("mac")
    trigger_id = payload.get("trigger_id")
    if isinstance(mac, str) and isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64:
        ignored = ((st.get("ignored_trigger_receipts") or {}).get(mac) or {}).get(trigger_id)
        if ignored:
            if payload.get("ts") != ignored.get("ts"):
                return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
            return jsonify(ignored["response"])
        receipts = st.setdefault("starter_trigger_receipts", {})
        existing = receipts.get(mac)
        if existing and existing.get("trigger_id") == trigger_id:
            if "ts" in existing and payload.get("ts") != existing["ts"]:
                return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
            if existing.get("response", {}).get("stopped"):
                _write_heats_xml(st)
            return jsonify(existing["response"])
        for key, press in (st.get("starter_stop_events") or {}).items():
            if press.get("mac") == mac and press.get("trigger_id") == trigger_id:
                if payload.get("ts") != press.get("ts"):
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                _write_heats_xml(st)
                return jsonify({"ok": True, "stopped": True, "run_key": key})
        for key, presses in (st.get("triggers_per_run") or {}).items():
            for lane, press in presses.items():
                if not press or press.get("mac") != mac or press.get("trigger_id") != trigger_id:
                    continue
                if payload.get("ts") != press.get("ts"):
                    logger.error(
                        "Tastendruck-ID mit abweichender Zeit: mac=%r trigger_id=%r",
                        mac[:32],
                        trigger_id,
                    )
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                parsed = _parse_attempt_key(key)
                if parsed is None:
                    logger.error("Ungueltiger Lauf in gespeichertem Tastendruck: %r", key)
                    return jsonify({"ok": False, "error": "invalid_recorded_run"}), 500
                if key in (st.get("run_done_event_ts") or {}):
                    _write_heats_xml(st)
                return jsonify(
                    {
                        "ok": True,
                        "press": {
                            **press,
                            "run": parsed[0],
                            "attempt": parsed[1],
                            "run_key": key,
                            "lane": lane,
                        },
                    }
                )
        for press in st.get("deferred_presses") or []:
            if press.get("mac") == mac and press.get("trigger_id") == trigger_id:
                if payload.get("ts") != press.get("ts"):
                    logger.error(
                        "Vorgemerkte Tastendruck-ID mit abweichender Zeit: mac=%r id=%r",
                        mac[:32],
                        trigger_id,
                    )
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                return jsonify({"ok": True, "deferred": True, "reason": "already_deferred"})
        for press in st.get("unresolved_finish_presses") or []:
            if press["mac"] == mac and press.get("trigger_id") == trigger_id:
                if payload.get("ts") != press["ts"]:
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                return jsonify({"ok": True, "reason": "manual_review", "id": press["id"]})
        for press in st.get("unresolved_lane_presses") or []:
            if press["mac"] == mac and press.get("trigger_id") == trigger_id:
                if payload.get("ts") != press["ts"]:
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                return jsonify({"ok": True, "reason": "manual_lane_review", "id": press["id"]})
        for press in st.get("reviewed_lane_presses") or []:
            if press["mac"] == mac and press.get("trigger_id") == trigger_id:
                if payload.get("ts") != press["ts"]:
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                return jsonify(
                    {"ok": True, "reason": "lane_reviewed", "run_key": press.get("run_key")}
                )
        for receipt in (st.get("finish_resolution_receipts") or {}).values():
            if receipt.get("mac") == mac and receipt.get("trigger_id") == trigger_id:
                if payload.get("ts") != receipt.get("ts"):
                    return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                return jsonify({
                    "ok": True, "finish": receipt.get("action") != "park",
                    "reason": "finish_reviewed", "run_key": receipt["run_key"],
                })
        for key, presses in (st.get("finish_per_run") or {}).items():
            for press in presses:
                if press.get("mac") == mac and press.get("trigger_id") == trigger_id:
                    if payload.get("ts") != press.get("ts"):
                        return jsonify({"ok": False, "error": "trigger_id_conflict"}), 422
                    return jsonify({"ok": True, "finish": True, "run_key": key})
    result = app.make_response(_handle_trigger(st, payload))
    data = result.get_json(silent=True)
    if isinstance(data, dict):
        reason = data.get("error") if result.status_code >= 400 else data.get("reason")
        if isinstance(reason, str):
            logger.warning(
                "Tastendruck HTTP %s: mac=%r trigger_id=%r grund=%r",
                result.status_code, str(mac)[:32], str(trigger_id)[:64], reason[:160],
            )
    if (result.status_code == 200 and isinstance(data, dict)
            and isinstance(mac, str) and isinstance(trigger_id, str) and 0 < len(trigger_id) <= 64
            and _lane_for_mac(st, mac) == STARTER_KEY):
        run_key = (data.get("press") or {}).get("run_key") or data.get("run_key")
        if not run_key and data.get("reason") == "double_press_too_fast":
            run_key = _attempt_key(int(st["current_run"]), int(st.get("current_attempt") or 1))
        if run_key:
            existing = (st.get("starter_trigger_receipts") or {}).get(mac)
            if not existing or existing.get("trigger_id") != trigger_id:
                _remember_starter_event(st, payload, run_key, data)
                save_state(st)
    return result


def _display_text(text: Any, limit: int = 30) -> str:
    """Bereinigt Anzeigetext und erhÃ¤lt Umlaute als UTF-8."""
    s = unicodedata.normalize("NFC", str(text or ""))
    return s.replace('"', "").replace("\\", "").strip()[:limit]


def _display_person_name(value: Any) -> str:
    """Zeigt Startkartennamen (Nachname zuerst) auf Displays mit Vorname zuerst."""
    name = unicodedata.normalize("NFC", str(value or "")).strip()
    if "," in name:
        surname, given_names = name.split(",", 1)
        name = f"{given_names.strip()} {surname.strip()}"
    else:
        parts = name.split()
        if len(parts) > 1:
            name = " ".join((*parts[1:], parts[0]))
    return _display_text(name)


def _lane_time(presses: Optional[dict[str, Any]], lane: str) -> Optional[int]:
    """Gestoppte Zeit (ms) einer Bahn in einem Lauf, None wenn nicht gestoppt/nicht gestartet."""
    starter = (presses or {}).get(STARTER_KEY)
    press = (presses or {}).get(lane)
    if not starter or not press:
        return None
    return max(0, int(press["ts"]) - int(starter["ts"]))


INFO_ALERTS_MAX: Final[int] = 4
INFO_LANES_MAX: Final[int] = 10
INFO_PI_ONLINE_MS: Final[int] = 30_000


def _info_alerts(now: int) -> list[tuple[str, str]]:
    state = _alert_state()
    try:
        if now - int(state.get("ts") or 0) > ALERT_STALE_MS:
            return []
    except (TypeError, ValueError):
        return []

    alerts: list[tuple[str, str]] = []
    for level, key, muted_key in (
        ("danger", "red_alerts", "red_muted"),
        ("warning", "yellow", "yellow_muted"),
    ):
        muted = set(state.get(muted_key) or [])
        for text in state.get(key) or []:
            if isinstance(text, str) and text not in muted:
                alerts.append((level, _display_text(text, 80)))
    return alerts


@app.get("/api/display")
def api_get_display():
    """
    Anzeigedaten fuer ein Taster-Display (GET /api/display?mac=...).

    role: none | starter | lane | info. state: ready | running | stopped | inactive.
    elapsed_ms: Laufzeit seit dem Start (nur state running), time_ms: gestoppte Zeit.
    last_*: letzter abgeschlossener Lauf (bei Bahn: letzte Zeit dieser Bahn).
    lanes (Starter, Zieleinlauf, Info): Bahnen als "bahn,zustand,ms;..." (w/r/s/i).
    wait_ms/since: optionale begrenzte Warteabfrage; state_seq ist die Aenderungskennung.
    """
    mac = request.args.get("mac", "").strip()
    try:
        wait_ms = int(request.args.get("wait_ms", "0"))
    except ValueError:
        return jsonify({"ok": False, "error": "invalid wait_ms"}), 400
    if not 0 <= wait_ms <= DISPLAY_LONG_POLL_MAX_MS:
        return jsonify({"ok": False, "error": "wait_ms out of range"}), 400
    since = request.args.get("since", "")
    if len(since) > 64:
        return jsonify({"ok": False, "error": "since out of range"}), 400

    state_seq = _state_change_token()
    root = load_state()
    st = _active_state(root)
    if not _maybe_advance_run(st):
        response = jsonify({
            "ok": False,
            "error": "state_busy",
            "message": "Der Wettkampfzustand ist gerade belegt. Bitte erneut versuchen.",
        })
        response.headers["Retry-After"] = "1"
        return response, 503
    lane = _lane_for_mac(st, mac) if mac else None
    if mac and wait_ms and since == state_seq:
        _wait_for_state_change(since, wait_ms)
        state_seq = _state_change_token()
        root = load_state()
        st = _active_state(root)
        if not _maybe_advance_run(st):
            response = jsonify({
                "ok": False,
                "error": "state_busy",
                "message": "Der Wettkampfzustand ist gerade belegt. Bitte erneut versuchen.",
            })
            response.headers["Retry-After"] = "1"
            return response, 503
        lane = _lane_for_mac(st, mac) if mac else None
    run = int(st.get("current_run") or 0)
    attempt = int(st.get("current_attempt") or 1)
    run_key = _attempt_key(run, attempt)
    cards = (st.get("startcards_per_run") or {}).get(str(run), [])
    all_presses = st.get("triggers_per_run") or {}
    presses = all_presses.get(run_key) or {}
    starter = presses.get(STARTER_KEY)
    now = now_ms()
    finished = st.get("run_finished_ts") is not None

    out: dict[str, Any] = {
        "role": "none",
        "shutdown": now < int(st.get("shutdown_until_ms", 0) or 0)
        or now < int((st.get("sleep_until") or {}).get(mac, 0) or 0),
        "low_battery_pct": _int_setting(st, "low_battery_pct", 10),
        "low_battery_min": _int_setting(st, "low_battery_min", 5),
        "battery_shutdown_mv": _int_setting(st, "battery_shutdown_mv", 3300),
        "battery_zero_mv": _int_setting(st, "battery_zero_mv", 3300),
        "battery_full_mv": _int_setting(st, "battery_full_mv", 4000),
        "lane": None,
        "run": run,
        "attempt": attempt,
        "state": "ready",
        "max_lane": int((st.get("startcards") or {}).get("max_lane") or 0),
        "combo": 1 if str((st.get("settings") or {}).get("starter_is_finish", "0")) == "1" else 0,
        "server_now": now,
        "elapsed_ms": None,
        "time_ms": None,
        "name": "",
        "discipline": "",
        "last_ms": None,
        "last_name": "",
        "last_run": None,
        "last_attempt": None,
        "start_locked_until_ms": int(st.get("start_locked_until_ms", 0) or 0),
        "operating_mode": root.get("operating_mode", MODE_OFFICIAL),
        "mode_session_id": root.get("mode_session_id", ""),
        "release_notice_id": root.get("release_notice_id") or "",
        "demo_round": int(st.get("demo_round") or 1) if root.get("operating_mode") == MODE_DEMO else 0,
        "assignable_max_lane": INFO_LANES_MAX,
        "allow_info": os.environ.get("ROLLE") != "bad",
    }
    out.update(_ota_offer_for(st, mac))
    out.update(_wifi_offer_for(st, mac))
    out["state_seq"] = state_seq
    if mac and _is_range_test_taster(st, mac):
        # Funktest: Taster zeigt nur die Signalstaerke (Rolle "range"); die Schwellen stammen aus den Grenzwerten
        warn, crit = limits_module.merged(st.get("settings", {}).get("limits"))["taster"]["rssi"]["values"]
        out["role"] = "range"
        out["rssi_warn"] = int(warn)
        out["rssi_crit"] = int(crit)
        return jsonify(out)
    if lane == INFO_KEY:
        out["role"] = "info"
        if starter:
            if finished:
                times = [
                    t for key in presses if key != STARTER_KEY
                    if (t := _lane_time(presses, key)) is not None
                ]
                out["state"] = "stopped"
                out["time_ms"] = max(times) if times else 0
            else:
                out["state"] = "running"
                out["elapsed_ms"] = max(0, now - int(starter["ts"]))
        cards_by_lane = {
            int(card["Bahn"]): card
            for card in cards
            if str(card.get("Bahn", "")).isdigit()
            and 1 <= int(card["Bahn"]) <= INFO_LANES_MAX
        }
        if (st.get("startcards") or {}).get("synthetic"):
            lane_numbers = sorted(cards_by_lane)
        else:
            lane_count = min(
                max(out["max_lane"], max(cards_by_lane, default=0)),
                INFO_LANES_MAX,
            )
            lane_numbers = list(range(1, lane_count + 1))
        lane_parts = []
        for lane_number in lane_numbers:
            lane_key = str(lane_number)
            card = cards_by_lane.get(lane_number)
            lane_time = _lane_time(presses, lane_key)
            if not card or (finished and lane_time is None):
                lane_state = "i"
            elif lane_time is not None:
                lane_state = "s"
            elif starter and not finished:
                lane_state = "r"
            else:
                lane_state = "w"
            lane_parts.append(
                f"{lane_number},{lane_state},{lane_time if lane_time is not None else -1}"
            )
        out["info_lane_count"] = len(lane_numbers)
        out["lanes"] = ";".join(lane_parts)
        out["info_lanes_done"] = sum(
            1 for key in presses if key != STARTER_KEY and _lane_time(presses, key) is not None
        )
        out["info_lanes_total"] = len(cards)

        pi_names = _info_pi_names()
        out["info_pi_count"] = len(pi_names)
        for index, name in enumerate(pi_names, 1):
            point = vitals_history.latest_pi(redis_store, name)
            age_s = -1
            is_online = False
            metrics = {"cpu_temp_x10": -1, "cpu_percent": -1, "mem_percent": -1}
            if point:
                age_ms = max(0, now - int(point[0]))
                age_s = min(age_ms // 1000, 65_534)
                is_online = age_ms <= INFO_PI_ONLINE_MS
                for field, value, multiplier in (
                    ("cpu_temp_x10", point[1], 10),
                    ("cpu_percent", point[2], 1),
                    ("mem_percent", point[3], 1),
                ):
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        metrics[field] = int(round(value * multiplier))
            out[f"info_pi_{index}_name"] = name
            out[f"info_pi_{index}_online"] = is_online
            out[f"info_pi_{index}_age_s"] = age_s
            for field, value in metrics.items():
                out[f"info_pi_{index}_{field}"] = value

        alerts = _info_alerts(now)
        out["info_alert_count"] = len(alerts)
        out["info_alert_shown"] = min(len(alerts), INFO_ALERTS_MAX)
        for index, (level, text) in enumerate(alerts[:INFO_ALERTS_MAX], 1):
            out[f"info_alert_level_{index}"] = level
            out[f"info_alert_{index}"] = text

        assigned_macs = {
            str(assigned_mac)
            for role, assigned_mac in (st.get("assignments") or {}).get("mapping", {}).items()
            if assigned_mac and role != INFO_KEY
        }
        vitals = st.get("vitals") or {}
        out["info_device_count"] = len(assigned_macs)
        out["info_online_count"] = sum(
            1 for assigned_mac in assigned_macs
            if (vital := vitals.get(assigned_mac))
            and vital.get("ts")
            and now - int(vital["ts"]) <= TASTER_ONLINE_TIMEOUT_MS
        )
        return jsonify(out)
    if lane is None:
        pending_lane = next(
            (k for k, v in ((st.get("assignments") or {}).get("pending") or {}).items() if v == mac),
            None,
        )
        out["pending_lane"] = pending_lane or ""
        return jsonify(out)

    previous_attempts = []
    if lane == FINISH_KEY:
        # Wie der Starter, aber Zeile i zeigt den i-ten Druck des Zieleinlaufs (Anzahl = Bahnen des Laufs)
        out["role"] = "finish"
        out["name"] = _display_text(f"{len(cards)} Schwimmer") if cards else ""
        out["discipline"] = _display_text(cards[0].get("Disziplin")) if cards else ""
        collected = (st.get("finish_per_run") or {}).get(run_key) or []
        count = len({str(c.get("Bahn")) for c in cards if str(c.get("Bahn")).isdigit()})
        parts = []
        for i in range(count):
            if i < len(collected) and starter:
                parts.append(f"{i + 1},s,{max(0, int(collected[i]['ts']) - int(starter['ts']))}")
            else:
                parts.append(f"{i + 1},{'r' if starter and not finished else 'w'},-1")
        out["lanes"] = ";".join(parts)
        if starter:
            if finished:
                out["state"] = "stopped"
                out["time_ms"] = max(
                    (max(0, int(p["ts"]) - int(starter["ts"])) for p in collected), default=0
                )
            else:
                out["state"] = "running"
                out["elapsed_ms"] = max(0, now - int(starter["ts"]))
        return jsonify(out)
    for key, previous_presses in all_presses.items():
        parsed = _parse_attempt_key(key)
        if parsed is None or not previous_presses or key == run_key:
            continue
        previous_run, previous_attempt = parsed
        previous_starter = previous_presses.get(STARTER_KEY)
        if previous_run <= run and previous_starter:
            previous_attempts.append(
                (int(previous_starter.get("ts", 0)), previous_run, previous_attempt, previous_presses)
            )
    previous_attempts.sort(reverse=True, key=lambda value: value[0])

    if lane == STARTER_KEY:
        out["role"] = "starter"
        out["name"] = _display_text(f"{len(cards)} Schwimmer") if cards else ""
        out["discipline"] = _display_text(cards[0].get("Disziplin")) if cards else ""
        # Alle Bahnen des Laufs: "bahn,zustand,ms;..." (w wartet, r laeuft, s gestoppt; ms nur bei s)
        parts = []
        for ln in sorted({str(c.get("Bahn")) for c in cards if str(c.get("Bahn")).isdigit()}, key=int):
            t = _lane_time(presses, ln)
            if t is not None:
                parts.append(f"{ln},s,{t}")
            else:
                parts.append(f"{ln},{'r' if starter and not finished else 'w'},-1")
        out["lanes"] = ";".join(parts)
        if starter:
            if finished:
                times = [t for ln in presses if ln != STARTER_KEY
                         if (t := _lane_time(presses, ln)) is not None]
                out["state"] = "stopped"
                out["time_ms"] = max(times) if times else 0
            else:
                out["state"] = "running"
                out["elapsed_ms"] = max(0, now - int(starter["ts"]))
        for _, previous_run, previous_attempt, previous_presses in previous_attempts:
            times = [t for ln in previous_presses if ln != STARTER_KEY
                     if (t := _lane_time(previous_presses, ln)) is not None]
            if times:
                out["last_ms"], out["last_run"], out["last_attempt"] = max(times), previous_run, previous_attempt
                break
        return jsonify(out)

    out["role"] = "lane"
    out["lane"] = int(lane) if str(lane).isdigit() else None
    card = next((c for c in cards if str(c.get("Bahn")) == str(lane)), None)
    if card is None:
        out["state"] = "inactive"
        out["name"] = "frei"
    else:
        out["name"] = _display_person_name(card.get("Name"))
        out["discipline"] = _display_text(card.get("Disziplin"))
        stopped = _lane_time(presses, str(lane))
        if stopped is not None:
            out["state"], out["time_ms"] = "stopped", stopped
        elif starter and not finished:
            out["state"] = "running"
            out["elapsed_ms"] = max(0, now - int(starter["ts"]))
    for _, previous_run, previous_attempt, previous_presses in previous_attempts:
        t = _lane_time(previous_presses, str(lane))
        if t is not None:
            prev_card = next(
                (c for c in (st.get("startcards_per_run") or {}).get(str(previous_run), [])
                 if str(c.get("Bahn")) == str(lane)), None)
            out["last_ms"], out["last_run"], out["last_attempt"] = t, previous_run, previous_attempt
            out["last_name"] = _display_person_name((prev_card or {}).get("Name"))
            break
    return jsonify(out)


@app.get("/api/run-status")
def api_get_run_status():
    """Aktueller Lauf sowie je Lauf Starter-Zeitstempel und gemessene Zeiten (ms) je Bahn."""
    root = load_state()
    st = _active_state(root)
    if not _maybe_advance_run(st):
        response = jsonify({
            "ok": False,
            "error": "state_busy",
            "message": "Der Wettkampfzustand ist gerade belegt. Bitte erneut versuchen.",
        })
        response.headers["Retry-After"] = "1"
        return response, 503
    runs: dict[str, Any] = {}
    current_run = int(st.get("current_run") or 0)
    current_attempt = int(st.get("current_attempt") or 1)
    current_key = _attempt_key(current_run, current_attempt)
    stopped_keys = set(st.get("stopped_by_starter") or [])
    for run_key, presses in (st.get("triggers_per_run") or {}).items():
        starter = (presses or {}).get(STARTER_KEY)
        starter_ts = starter.get("ts") if starter else None
        times: dict[str, int] = {}
        if isinstance(starter_ts, int):
            for lane, press in presses.items():
                if lane == STARTER_KEY or not press:
                    continue
                times[str(lane)] = press["ts"] - starter_ts
        adopted = _adopted_versions(st, run_key)
        runs[str(run_key)] = {
            "started": starter_ts is not None,
            "starter_ts": starter_ts,
            "times_ms": times,
            "running": starter_ts is not None and run_key == current_key and st.get("run_finished_ts") is None,
            "stopped_by_starter": run_key in stopped_keys,
            "start_deviation": (st.get("start_deviation") or {}).get(run_key) or {},
            "finish": _finish_info(st, run_key),
            "adopted": [
                {"label": _attempt_key(_parse_attempt_key(run_key)[0], v["attempt"]), "lanes": v["lanes"]}
                for v in adopted
            ] if _parse_attempt_key(run_key) else [],
        }
    finished = st.get("run_finished_ts")
    next_in = None
    if finished is not None:
        next_in = max(0, _auto_next_delay_ms(st) - (now_ms() - int(finished))) / 1000
    lockout_remaining = max(0, int(st.get("start_locked_until_ms", 0) or 0) - now_ms()) / 1000
    return jsonify(
        {
            "current_run": current_run,
            "current_attempt": current_attempt,
            "current_key": current_key,
            "current_label": (
                f"Demo {int(st.get('demo_round') or 1)}"
                if root.get("operating_mode") == MODE_DEMO else current_key
            ),
            "operating_mode": root.get("operating_mode", MODE_OFFICIAL),
            "mode_session_id": root.get("mode_session_id"),
            "release_notice_id": root.get("release_notice_id"),
            "mode_tasters": _mode_taster_status(root, now_ms()),
            "start_lockout_remaining_s": lockout_remaining,
            "server_now": now_ms(),
            "next_run_in_s": next_in,
            "clock_sync": _clock_sync_status(st, now_ms()),
            "unresolved_finish_presses": [
                {
                    **press,
                    "candidates": _late_finish_candidates(st, int(press["ts"]), press["mac"]),
                    "start_context": _review_start_context(st, int(press["ts"])),
                }
                for press in st.get("unresolved_finish_presses") or []
            ],
            "unresolved_lane_presses": [
                {
                    **press,
                    "candidates": _lane_review_candidates(st, int(press["ts"])),
                    "start_context": _review_start_context(st, int(press["ts"])),
                }
                for press in st.get("unresolved_lane_presses") or []
            ],
            "parked_lane_presses": [
                press for press in st.get("reviewed_lane_presses") or []
                if press.get("action") == "park"
            ],
            "parked_finish_presses": [
                {"id": item_id, **receipt}
                for item_id, receipt in (st.get("finish_resolution_receipts") or {}).items()
                if receipt.get("action") == "park"
            ],
            "rejected_tasters": [
                {
                    "letter": t.get("letter"),
                    "mac": t.get("mac"),
                    "pending": vital.get("trigger_rejected") is True,
                    "online": bool(vital.get("ts"))
                    and now_ms() - int(vital["ts"]) <= TASTER_ONLINE_TIMEOUT_MS,
                }
                for t in st.get("tasters", [])
                if (vital := (st.get("vitals") or {}).get(t.get("mac")) or {}).get(
                    "trigger_rejection_seen"
                ) is True
            ],
            "runs": runs,
        }
    )


@app.post("/api/current-run")
def api_post_current_run():
    """Bereitet einen neuen Versuch vor, ohne bereits gemessene Zeiten zu verÃ¤ndern."""
    root = load_state()
    st = _active_state(root)
    payload = request.get_json(force=True, silent=True) or {}
    try:
        run = int(payload.get("run"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid run"}), 400
    if run < 1:
        return jsonify({"ok": False, "error": "invalid run"}), 400
    attempt = _prepare_attempt(st, run)
    save_state(st)
    _write_heats_xml(st)
    return jsonify(
        {
            "ok": True,
            "current_run": run,
            "current_attempt": attempt,
            "current_key": _attempt_key(run, attempt),
            "start_locked_until_ms": st["start_locked_until_ms"],
            "operating_mode": root.get("operating_mode", MODE_OFFICIAL),
        }
    )


@app.post("/api/abort-run")
def api_post_abort_run():
    """Bricht den laufenden Versuch ab und bereitet eine neue Version desselben Laufs vor."""
    root = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    event_mode = payload.get("mode")
    event_session = payload.get("mode_session_id")
    if root.get("operating_mode") == MODE_DEMO:
        if event_mode not in (None, MODE_DEMO) or (
            event_session is not None and event_session != root.get("mode_session_id")
        ):
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = _demo_state_view(root)
    else:
        if event_mode not in (None, MODE_OFFICIAL) or (
            event_session is not None and event_session != root.get("mode_session_id")
        ) or (
            root.get("mode_protocol_enforced")
            and (event_mode != MODE_OFFICIAL or event_session != root.get("mode_session_id"))
        ):
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = root
    mac = str(payload.get("mac") or "").strip()
    request_id = str(payload.get("request_id") or "").strip()
    if not mac or not request_id:
        return jsonify({"ok": False, "error": "missing mac or request_id"}), 400
    if _lane_for_mac(st, mac) != STARTER_KEY:
        return jsonify({"ok": False, "error": "abort is only available on the starter"}), 403

    requests = st.setdefault("abort_requests", {})
    previous = requests.get(mac)
    if previous and previous.get("request_id") == request_id:
        return jsonify(
            {
                "ok": True,
                "current_run": previous["run"],
                "current_attempt": previous["attempt"],
                "current_key": previous["key"],
            }
        )

    run = int(st.get("current_run") or 0)
    attempt = int(st.get("current_attempt") or 1)
    current_key = _attempt_key(run, attempt)
    current_presses = (st.get("triggers_per_run") or {}).get(current_key) or {}
    if not current_presses.get(STARTER_KEY) or st.get("run_finished_ts") is not None:
        return jsonify({"ok": False, "error": "no running attempt to abort"}), 409

    attempt = _prepare_attempt(st, run)
    key = _attempt_key(run, attempt)
    requests[mac] = {
        "request_id": request_id,
        "run": run,
        "attempt": attempt,
        "key": key,
    }
    st["abort_requests"] = requests
    save_state(st)
    _write_heats_xml(st)
    return jsonify(
        {
            "ok": True,
            "current_run": run,
            "current_attempt": attempt,
            "current_key": key,
            "start_locked_until_ms": st["start_locked_until_ms"],
        }
    )


@app.post("/api/abort-press")
def api_post_abort_press():
    """Bricht nur den Versuch ab, zu dem der zugehoerige Starterdruck verarbeitet wurde."""
    root = load_state()
    payload = request.get_json(force=True, silent=True) or {}
    event_mode = payload.get("mode")
    event_session = payload.get("mode_session_id")
    if root.get("operating_mode") == MODE_DEMO:
        if event_mode not in (None, MODE_DEMO) or (
            event_session is not None and event_session != root.get("mode_session_id")
        ):
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = _demo_state_view(root)
    else:
        if event_mode not in (None, MODE_OFFICIAL) or (
            event_session is not None and event_session != root.get("mode_session_id")
        ) or (
            root.get("mode_protocol_enforced")
            and (event_mode != MODE_OFFICIAL or event_session != root.get("mode_session_id"))
        ):
            return jsonify({"ok": True, "ignored": True, "reason": "stale_mode_event"})
        st = root
    mac = payload.get("mac")
    trigger_id = payload.get("trigger_id")
    if not isinstance(mac, str) or not isinstance(trigger_id, str) or not 0 < len(trigger_id) <= 64:
        return jsonify({"ok": False, "error": "missing mac or trigger_id"}), 400
    if _lane_for_mac(st, mac) != STARTER_KEY:
        return jsonify({"ok": False, "error": "abort is only available on the starter"}), 403
    requests = st.setdefault("abort_requests", {})
    request_id = "press:" + trigger_id
    previous = requests.get(mac)
    if previous and previous.get("request_id") == request_id:
        return jsonify({"ok": True, "current_run": previous["run"],
                        "current_attempt": previous["attempt"], "current_key": previous["key"]})
    receipt = (st.get("starter_trigger_receipts") or {}).get(mac)
    if not receipt or receipt.get("trigger_id") != trigger_id:
        return jsonify({"ok": False, "error": "starter press not found"}), 409
    run = int(st.get("current_run") or 0)
    current_key = _attempt_key(run, int(st.get("current_attempt") or 1))
    if receipt.get("run_key") != current_key or not (
        (st.get("triggers_per_run") or {}).get(current_key) or {}
    ).get(STARTER_KEY):
        return jsonify({"ok": False, "error": "run has changed"}), 409
    aborted = set(st.get("aborted_attempts") or [])
    aborted.add(current_key)
    st["aborted_attempts"] = sorted(aborted)
    attempt = _prepare_attempt(st, run)
    key = _attempt_key(run, attempt)
    requests[mac] = {"request_id": request_id, "run": run, "attempt": attempt, "key": key}
    save_state(st)
    _write_heats_xml(st)
    return jsonify({"ok": True, "current_run": run, "current_attempt": attempt, "current_key": key})


@app.post("/api/test/reset-run")
def api_test_reset_run():
    """Nur zum Testen: Messung des aktuellen Laufs verwerfen."""
    st = _active_state(load_state())
    run = int(st.get("current_run") or 0)
    attempt = int(st.get("current_attempt") or 1)
    run_key = _attempt_key(run, attempt)
    (st.get("triggers_per_run") or {}).pop(run_key, None)
    (st.get("finish_per_run") or {}).pop(run_key, None)
    (st.get("finish_assign") or {}).pop(run_key, None)
    (st.get("finish_parked") or {}).pop(run_key, None)
    (st.get("finish_adopted") or {}).pop(run_key, None)
    (st.get("start_deviation") or {}).pop(run_key, None)
    (st.get("prestart_presses") or {}).pop(run_key, None)
    st["stopped_by_starter"] = [k for k in (st.get("stopped_by_starter") or []) if k != run_key]
    st["run_finished_ts"] = None
    save_state(st)
    return jsonify({"ok": True, "run": run_key})


def _heats_for_xml(st: State) -> list[tuple[int, int, dict[int, int]]]:
    """
    Versuche als (Laufnummer, Versuch, {Bahn: ms}) fuer JAuswertung.

    JAuswertung fuehrt die Laufnummer der Startkarten als <event>; Wiederholungsversuche
    werden als <heat> nummeriert (z. B. Lauf 5, Versuch 2 = 5/2).
    Ein Lauf gilt als fertig, wenn alle Bahnen eine Zeit
    haben oder der Lauf schon vor dem aktuellen liegt (Bahnen ohne Zeit fehlen dann).
    """
    cards_per_run = st.get("startcards_per_run") or {}
    event_of: dict[int, int] = {}
    for run, cards in cards_per_run.items():
        try:
            event_of[int(run)] = int(float((cards[0].get("Wettkampf") or 1)))
        except (ValueError, TypeError, IndexError):
            event_of[int(run)] = 1
    current = int(st.get("current_run") or 0)
    current_attempt = int(st.get("current_attempt") or 1)
    current_key = _attempt_key(current, current_attempt)
    heats = []
    for run_key, lane_times in determine_lane_times_per_run(st).items():
        parsed = _parse_attempt_key(run_key)
        if parsed is None:
            continue
        if run_key in (st.get("aborted_attempts") or []):
            continue
        run, attempt = parsed
        if run not in event_of or not lane_times:
            continue
        expected = {int(c["Bahn"]) for c in cards_per_run.get(str(run), []) if str(c.get("Bahn")).isdigit()}
        if (run > current or run_key == current_key) and not expected <= set(lane_times):
            continue
        heats.append((run, attempt, lane_times))
    # Uebernommene Zieleinlauf-Zeiten: je Uebertragung eine eigene Unterversion des Laufs
    for run_key in (st.get("finish_adopted") or {}):
        if run_key in (st.get("aborted_attempts") or []):
            continue
        parsed = _parse_attempt_key(run_key)
        if parsed is None or parsed[0] not in event_of:
            continue
        for entry in _adopted_versions(st, run_key):
            if entry.get("lanes"):
                heats.append(
                    (parsed[0], int(entry["attempt"]), {int(lane): int(ms) for lane, ms in entry["lanes"].items()})
                )
    return sorted(heats, key=lambda heat: (heat[0], heat[1]))


def _write_heats_xml(st: State) -> str:
    """Erzeugt das Ergebnis-XML und sichert es zusaetzlich als Datei."""
    if st.get("_demo_root") is not None:
        return create_xml_heats([])
    with _measure_lock_part("ergebnis_xml"):
        xml = create_xml_heats(_heats_for_xml(st))
        try:
            os.makedirs(os.path.dirname(HEATS_XML_PATH), exist_ok=True)
            with open(HEATS_XML_PATH, "w", encoding="utf-8") as f:
                f.write(xml)
            logger.info(f"Wrote results file to {HEATS_XML_PATH}")
        except OSError as exc:
            logger.warning(f"Could not write {HEATS_XML_PATH}: {exc}")
        return xml


@app.route("/legacy/heats.xml")
@app.route("/heats.xml")
def serve_heats_xml():
    # Immer aus dem aktuellen Stand erzeugen, damit JAuswertung nie veraltete Zeiten abholt
    return Response(
        _write_heats_xml(load_state()),
        mimetype="application/xml",
        headers={"Content-Disposition": "attachment; filename=heats.xml"},
    )


@app.get("/tasters")
def tasters_page() -> str:
    return render_template("tasters.html", version=APP_VERSION)


LaneTimesPerRun = dict[str, dict[int, int]]  # run/attempt -> lane -> time_ms


def determine_lane_times_per_run(state: Optional[State] = None) -> LaneTimesPerRun:
    """
    Determine time per lane for each run.

    For each run:
      - reads starter press timestamp (lane key = `starter_key`)
      - for each other lane with at least one PressEvent, uses the first press ts
      - computes delta to starter ts

    Returns:
        lane_times: A dictionary which stores the time for a run and a delta
    """
    lane_times: LaneTimesPerRun = {}
    state = state or load_state()
    for run, presses_by_run in (state.get("triggers_per_run") or {}).items():
        if not presses_by_run:
            logger.warning(f"No presses recorded for {run=}")
            continue

        starter_presses = presses_by_run.get(STARTER_KEY)
        if not starter_presses:
            logger.warning(f"No starter press recorded for {run=}")
            continue

        if not isinstance(starter_ts := starter_presses.get("ts"), int):
            logger.warning(f"Starter press ts is not an int for {run=}")
            continue

        run_times: dict[int, int] = {}
        # Sort lanes
        presses_by_run = sort_lane_times_by_lane(presses_by_run)
        for lane, lane_presses in presses_by_run.items():
            if lane == STARTER_KEY:
                continue

            if not lane_presses:
                logger.warning(f"No press recorded for {lane=} in {run=}")
                continue

            lane_ts = lane_presses.get("ts")
            if not isinstance(lane_ts, int):
                logger.warning(f"Lane press ts is not an int for {lane=} in {run=}")
                continue

            delta = lane_ts - starter_ts
            if delta < 0:
                logger.warning(
                    f"Lane press ts is before starter press ts for {lane=} in {run=} ({delta=})"
                )
                continue

            run_times[int(lane)] = delta

        lane_times[run] = run_times
    return lane_times


def sort_lane_times_by_lane(presses_by_lane: dict[str, PressEvent]) -> dict[str, PressEvent]:
    """
    Sort lane time of ``presses_by_lane`` ascending.

    Args:
        presses_by_lane: The time per lane.

    Returns:
        the sorted lane time dict.
    """

    def lane_sort_key(lane: str):
        s = str(lane).strip()
        return (0, int(s)) if s.isdigit() else (1, s)

    return dict(sorted(presses_by_lane.items(), key=lambda kv: lane_sort_key(kv[0])))


def main():
    port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    threading.Thread(target=_record_pi_vitals, daemon=True).start()
    threading.Thread(target=_longterm_vitals_loop, args=(threading.Event(),), daemon=True).start()
    app.run(host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
