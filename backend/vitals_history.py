"""Verlauf der Vitaldaten je Taster (Redis-Liste, begrenzt auf die letzten Stunden)."""
from __future__ import annotations

import json
import math
import statistics
from typing import Any, Final


KEY_PREFIX: Final[str] = "VITALS_HIST:"
STARTS_KEY: Final[str] = "RUN_STARTS"
KEEP_HOURS: Final[int] = 48
# Die Taster melden alle 10 s; etwas Reserve fuer schnellere Meldungen
MAX_POINTS: Final[int] = KEEP_HOURS * 360 + 60
FIELDS: Final[tuple[str, ...]] = ("battery", "vbat", "temp", "humidity", "rssi")
BATTERY_ESTIMATE_WINDOW_MS: Final[int] = 90 * 60 * 1000
BATTERY_ESTIMATE_BIN_MS: Final[int] = 5 * 60 * 1000
BATTERY_ESTIMATE_MAX_POINTS: Final[int] = 600
PI_PREFIX: Final[str] = "PI_HIST:"
PI_FIELDS: Final[tuple[str, ...]] = ("cpu_temp", "cpu_percent", "mem_percent")
CHARGER_KEY: Final[str] = "CHARGER_HIST"
CHARGER_FIELDS: Final[tuple[str, ...]] = ("temp", "humidity", "current_a")
CHARGER_MAX_POINTS: Final[int] = KEEP_HOURS * 720 + 120
CLOCK_OFFSET_PREFIX: Final[str] = "CLOCK_OFFSET_HIST:"
CLOCK_OFFSET_MAX_POINTS: Final[int] = KEEP_HOURS * 360 + 60


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def add(r: Any, mac: str, ts_ms: int, vital: dict[str, Any]) -> None:
    """Haengt einen Messpunkt an; Fehler duerfen die Vitalmeldung nie stoeren."""
    try:
        point = [ts_ms] + [_num(vital.get(f)) for f in FIELDS]
        key = KEY_PREFIX + mac
        pipe = r.pipeline()
        pipe.rpush(key, json.dumps(point, separators=(",", ":")))
        pipe.ltrim(key, -MAX_POINTS, -1)
        pipe.execute()
    except Exception:  # noqa: BLE001
        pass


LABELS_KEY: Final[str] = "VITALS_LABELS"


def set_label(r: Any, mac: str, letter: Any) -> None:
    """Merkt sich den Buchstaben je MAC, damit der Verlauf auch nach Wettkampfende beschriftet bleibt."""
    if not letter:
        return
    try:
        r.hset(LABELS_KEY, mac, str(letter))
    except Exception:  # noqa: BLE001
        pass


def known(r: Any, since_ms: int = 0) -> list[dict[str, Any]]:
    """Alle Taster mit Verlauf im Zeitraum (auch solche, die gerade nicht angemeldet sind)."""
    out: list[dict[str, Any]] = []
    try:
        labels = r.hgetall(LABELS_KEY) or {}
        for key in r.scan_iter(match=KEY_PREFIX + "*"):
            last = r.lindex(key, -1)
            if last is None or json.loads(last)[0] < since_ms:
                continue
            mac = key[len(KEY_PREFIX):]
            out.append({"mac": mac, "letter": labels.get(mac)})
    except Exception:  # noqa: BLE001
        return []
    return sorted(out, key=lambda e: (e["letter"] is None, str(e["letter"] or ""), e["mac"]))


def history(r: Any, mac: str, since_ms: int = 0) -> list[list[Any]]:
    try:
        raw = r.lrange(KEY_PREFIX + mac, 0, -1)
    except Exception:  # noqa: BLE001
        return []
    points: list[list[Any]] = []
    for item in raw:
        try:
            p = json.loads(item)
        except ValueError:
            continue
        if isinstance(p, list) and len(p) == len(FIELDS) + 1 and p[0] >= since_ms:
            points.append(p)
    return points


def estimate_battery_remaining_minutes(
    r: Any, mac: str, shutdown_mv: int, now_ms: int
) -> int | None:
    """Estimate minutes to the configured shutdown voltage from a recent voltage trend."""
    if shutdown_mv == 0 or not 3000 <= shutdown_mv <= 4200:
        return None

    raw = r.lrange(KEY_PREFIX + mac, -BATTERY_ESTIMATE_MAX_POINTS, -1)
    samples: list[tuple[int, float]] = []
    since_ms = now_ms - BATTERY_ESTIMATE_WINDOW_MS
    for item in raw:
        try:
            point = json.loads(item)
        except (TypeError, ValueError):
            continue
        if not isinstance(point, list) or len(point) != len(FIELDS) + 1:
            continue
        ts, voltage = _num(point[0]), _num(point[2])
        if ts is None or voltage is None or not math.isfinite(ts) or not math.isfinite(voltage):
            continue
        ts_ms = int(ts)
        if since_ms <= ts_ms <= now_ms and 2.0 <= voltage <= 4.5:
            samples.append((ts_ms, voltage))

    if not samples:
        return None
    samples.sort(key=lambda sample: sample[0])
    latest_ts, latest_voltage = samples[-1]
    if now_ms - latest_ts > 60_000:
        return None
    if latest_voltage * 1000 <= shutdown_mv:
        return 0
    if len(samples) < 6 or any(
        later[0] - earlier[0] > 15 * 60 * 1000
        for earlier, later in zip(samples, samples[1:])
    ):
        return None

    buckets: dict[int, list[tuple[int, float]]] = {}
    for sample in samples:
        buckets.setdefault(sample[0] // BATTERY_ESTIMATE_BIN_MS, []).append(sample)
    bins = [
        (
            statistics.median(ts for ts, _ in values),
            statistics.median(voltage for _, voltage in values),
        )
        for _, values in sorted(buckets.items())
    ]
    if len(bins) < 6 or bins[-1][0] - bins[0][0] < 30 * 60 * 1000:
        return None

    start = bins[:3]
    end = bins[-3:]
    elapsed_min = (
        statistics.median(ts for ts, _ in end)
        - statistics.median(ts for ts, _ in start)
    ) / 60_000
    drop_mv = (
        statistics.median(voltage for _, voltage in start)
        - statistics.median(voltage for _, voltage in end)
    ) * 1000
    if elapsed_min <= 0 or drop_mv < 30:
        return None

    rate_mv_per_min = drop_mv / elapsed_min
    remaining = (latest_voltage * 1000 - shutdown_mv) / rate_mv_per_min
    return max(0, int(round(remaining)))


def add_clock_offset(
    r: Any, mac: str, ts_ms: int, measured_ms: int, applied_ms: int
) -> None:
    """Speichert die Einweg-Differenz; das dritte Feld bleibt für alte Diagrammdaten."""
    try:
        point = [ts_ms, measured_ms, applied_ms]
        key = CLOCK_OFFSET_PREFIX + mac
        pipe = r.pipeline()
        pipe.rpush(key, json.dumps(point, separators=(",", ":")))
        pipe.ltrim(key, -CLOCK_OFFSET_MAX_POINTS, -1)
        pipe.execute()
    except Exception:  # noqa: BLE001
        pass


def clock_offset_history(r: Any, mac: str, since_ms: int = 0) -> list[list[Any]]:
    try:
        raw = r.lrange(CLOCK_OFFSET_PREFIX + mac, 0, -1)
    except Exception:  # noqa: BLE001
        return []
    points: list[list[Any]] = []
    for item in raw:
        try:
            point = json.loads(item)
        except ValueError:
            continue
        if (
            isinstance(point, list)
            and len(point) == 3
            and isinstance(point[0], (int, float))
            and point[0] >= since_ms
        ):
            points.append(point)
    return points


def add_pi(r: Any, name: str, ts_ms: int, node: dict[str, Any]) -> None:
    """Messpunkt eines Pi (CPU-Temperatur, CPU-Last, Arbeitsspeicher)."""
    try:
        point = [ts_ms] + [_num(node.get(f)) for f in PI_FIELDS]
        key = PI_PREFIX + name
        pipe = r.pipeline()
        pipe.rpush(key, json.dumps(point, separators=(",", ":")))
        pipe.ltrim(key, -MAX_POINTS, -1)
        pipe.execute()
    except Exception:  # noqa: BLE001
        pass


def history_pi(r: Any, name: str, since_ms: int = 0) -> list[list[Any]]:
    try:
        raw = r.lrange(PI_PREFIX + name, 0, -1)
    except Exception:  # noqa: BLE001
        return []
    points: list[list[Any]] = []
    for item in raw:
        try:
            p = json.loads(item)
        except ValueError:
            continue
        if isinstance(p, list) and len(p) == len(PI_FIELDS) + 1 and p[0] >= since_ms:
            points.append(p)
    return points


def latest_pi(r: Any, name: str) -> list[Any] | None:
    """Liest nur den neuesten Pi-Messpunkt aus Redis."""
    raw = r.lindex(PI_PREFIX + name, -1)
    if raw is None:
        return None
    try:
        point = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(point, list)
        or len(point) != len(PI_FIELDS) + 1
        or isinstance(point[0], bool)
        or not isinstance(point[0], (int, float))
    ):
        return None
    return point


def add_charger(r: Any, ts_ms: int, status: dict[str, Any]) -> None:
    """Messpunkt der Ladekoffer-Sensoren (Temperatur, Luftfeuchte, Strom)."""
    try:
        point = [ts_ms] + [_num(status.get(f)) for f in CHARGER_FIELDS]
        pipe = r.pipeline()
        pipe.rpush(CHARGER_KEY, json.dumps(point, separators=(",", ":")))
        pipe.ltrim(CHARGER_KEY, -CHARGER_MAX_POINTS, -1)
        pipe.execute()
    except Exception:  # noqa: BLE001
        pass


def history_charger(r: Any, since_ms: int = 0) -> list[list[Any]]:
    try:
        raw = r.lrange(CHARGER_KEY, 0, -1)
    except Exception:  # noqa: BLE001
        return []
    points: list[list[Any]] = []
    for item in raw:
        try:
            point = json.loads(item)
        except ValueError:
            continue
        if isinstance(point, list) and len(point) in (3, 4) and point[0] >= since_ms:
            points.append(point + [None] if len(point) == 3 else point)
    return points


def add_start(r: Any, ts_ms: int, run_key: str) -> None:
    """Merkt sich einen Laufstart (senkrechte Linie im Diagramm)."""
    try:
        pipe = r.pipeline()
        pipe.rpush(STARTS_KEY, json.dumps([ts_ms, run_key], separators=(",", ":")))
        pipe.ltrim(STARTS_KEY, -200, -1)
        pipe.execute()
    except Exception:  # noqa: BLE001
        pass


def starts(r: Any, since_ms: int = 0) -> list[list[Any]]:
    try:
        raw = r.lrange(STARTS_KEY, 0, -1)
    except Exception:  # noqa: BLE001
        return []
    out: list[list[Any]] = []
    for item in raw:
        try:
            p = json.loads(item)
        except ValueError:
            continue
        if isinstance(p, list) and len(p) == 2 and p[0] >= since_ms:
            out.append(p)
    return out
