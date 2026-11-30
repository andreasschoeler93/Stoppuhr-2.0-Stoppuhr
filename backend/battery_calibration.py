"""Per-device reference cycles for estimating battery time to shutdown."""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Any, Final


SAMPLE_INTERVAL_MS: Final[int] = 5 * 60 * 1000
MIN_CYCLE_DURATION_MS: Final[int] = 30 * 60 * 1000
MIN_CYCLE_SAMPLES: Final[int] = 6
MIN_START_HEADROOM_MV: Final[int] = 300
NEAR_CUTOFF_MARGIN_MV: Final[int] = 50
VOLTAGE_BUCKET_MV: Final[int] = 50
MAX_INTERPOLATION_GAP_MV: Final[int] = 150
MAX_CYCLES: Final[int] = 2


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def start(profile: dict[str, Any], ts_ms: int, voltage: Any, shutdown_mv: int) -> None:
    """Begin a manually confirmed full-charge reference cycle."""
    if profile.get("active"):
        raise ValueError("A battery calibration is already active.")
    if not 3000 <= shutdown_mv <= 4200:
        raise ValueError("Battery shutdown voltage must be enabled.")
    voltage_value = finite_number(voltage)
    if voltage_value is None or not 2.5 <= voltage_value <= 4.5:
        raise ValueError("A valid battery voltage is required.")

    profile.setdefault("cycles", [])
    profile["active"] = {
        "started_at": ts_ms,
        "shutdown_mv": shutdown_mv,
        "samples": [[ts_ms, round(voltage_value, 4)]],
        "near_cutoff_ts": None,
    }
    profile["last_result"] = "running"


def cancel(profile: dict[str, Any], result: str = "cancelled") -> None:
    if profile.pop("active", None) is not None:
        profile["last_result"] = result


def _record_sample(active: dict[str, Any], ts_ms: int, voltage: float) -> None:
    shutdown_mv = int(active["shutdown_mv"])
    voltage_mv = voltage * 1000
    samples = active["samples"]
    last_ts = int(samples[-1][0])
    near_cutoff = voltage_mv <= shutdown_mv + NEAR_CUTOFF_MARGIN_MV

    if near_cutoff or ts_ms - last_ts >= SAMPLE_INTERVAL_MS:
        if ts_ms > last_ts:
            samples.append([ts_ms, round(voltage, 4)])

    if near_cutoff:
        active["near_cutoff_ts"] = ts_ms
    elif voltage_mv > shutdown_mv + 2 * NEAR_CUTOFF_MARGIN_MV:
        active["near_cutoff_ts"] = None


def _complete(profile: dict[str, Any], completed_at_ms: int) -> None:
    active = profile.pop("active", None)
    if not active:
        return

    samples = active.get("samples")
    shutdown_mv = int(active["shutdown_mv"])
    started_at = int(active["started_at"])
    start_voltage = finite_number(samples[0][1]) if isinstance(samples, list) and samples else None
    if (
        not isinstance(samples, list)
        or start_voltage is None
        or completed_at_ms - started_at < MIN_CYCLE_DURATION_MS
        or len(samples) < MIN_CYCLE_SAMPLES
        or start_voltage * 1000 - shutdown_mv < MIN_START_HEADROOM_MV
    ):
        profile["last_result"] = "incomplete"
        return

    cycles = profile.setdefault("cycles", [])
    cycles.append({
        "started_at": started_at,
        "completed_at": completed_at_ms,
        "shutdown_mv": shutdown_mv,
        "samples": samples,
    })
    profile["cycles"] = cycles[-MAX_CYCLES:]
    profile["last_result"] = "completed"


def record_vital(
    profile: dict[str, Any],
    previous: dict[str, Any],
    current: dict[str, Any],
    shutdown_mv: int,
    online_timeout_ms: int,
) -> None:
    """Record a sample or finish a cycle after the device reboots at cutoff."""
    active = profile.get("active")
    if not isinstance(active, dict):
        return

    if int(active.get("shutdown_mv", 0)) != shutdown_mv:
        cancel(profile, "cutoff_changed")
        return

    current_voltage = finite_number(current.get("vbat"))
    previous_uptime = finite_number(previous.get("uptime_s"))
    current_uptime = finite_number(current.get("uptime_s"))
    previous_ts = finite_number(previous.get("ts"))
    current_ts = finite_number(current.get("ts"))
    rebooted = (
        previous_uptime is not None
        and current_uptime is not None
        and current_uptime < previous_uptime
    )
    gap_ms = (
        current_ts - previous_ts
        if current_ts is not None and previous_ts is not None
        else 0
    )
    cutoff_seen = active.get("near_cutoff_ts") is not None
    uptime_known = previous_uptime is not None and current_uptime is not None
    recharged_after_gap = (
        not uptime_known
        and gap_ms > online_timeout_ms
        and current_voltage is not None
        and current_voltage * 1000 >= shutdown_mv + 3 * NEAR_CUTOFF_MARGIN_MV
    )

    if cutoff_seen and (rebooted or recharged_after_gap):
        _complete(profile, int(active["near_cutoff_ts"]))
        return
    if rebooted:
        cancel(profile, "interrupted")
        return
    if current_voltage is not None and current_ts is not None:
        _record_sample(active, int(current_ts), current_voltage)


def status(profile: dict[str, Any] | None, shutdown_mv: int | None = None) -> dict[str, Any]:
    profile = profile or {}
    cycles = profile.get("cycles")
    matching_cycles = [
        cycle for cycle in cycles
        if isinstance(cycle, dict)
        and (shutdown_mv is None or cycle.get("shutdown_mv") == shutdown_mv)
    ] if isinstance(cycles, list) else []
    last_result = profile.get("last_result")
    if cycles and not matching_cycles and not profile.get("active"):
        last_result = "cutoff_changed"
    return {
        "cycles_completed": len(matching_cycles),
        "active": isinstance(profile.get("active"), dict),
        "near_cutoff": bool(
            isinstance(profile.get("active"), dict)
            and profile["active"].get("near_cutoff_ts") is not None
        ),
        "last_result": last_result,
    }


def estimate_remaining_minutes(
    profile: dict[str, Any] | None, voltage: float, shutdown_mv: int
) -> int | None:
    """Interpolate time-to-cutoff from the latest one or two reference cycles."""
    voltage_value = finite_number(voltage)
    if profile is None or shutdown_mv <= 0 or voltage_value is None:
        return None
    if voltage_value * 1000 <= shutdown_mv:
        return 0

    buckets: dict[int, list[float]] = defaultdict(list)
    cycles = profile.get("cycles")
    if not isinstance(cycles, list):
        return None
    for cycle in cycles[-MAX_CYCLES:]:
        if not isinstance(cycle, dict) or cycle.get("shutdown_mv") != shutdown_mv:
            continue
        completed_at = finite_number(cycle.get("completed_at"))
        samples = cycle.get("samples")
        if completed_at is None or not isinstance(samples, list):
            continue
        for sample in samples:
            if not isinstance(sample, list) or len(sample) != 2:
                continue
            ts_ms = finite_number(sample[0])
            sample_voltage = finite_number(sample[1])
            if ts_ms is None or sample_voltage is None:
                continue
            remaining = max(0.0, (completed_at - ts_ms) / 60_000)
            bucket_mv = int(round(sample_voltage * 1000 / VOLTAGE_BUCKET_MV)) * VOLTAGE_BUCKET_MV
            buckets[bucket_mv].append(remaining)

    if not buckets:
        return None

    points = sorted((mv, statistics.median(values)) for mv, values in buckets.items())
    monotonic_points: list[tuple[int, float]] = []
    largest_remaining = 0.0
    for voltage_mv, minutes in points:
        largest_remaining = max(largest_remaining, minutes)
        monotonic_points.append((voltage_mv, largest_remaining))

    query_mv = voltage_value * 1000
    if query_mv < monotonic_points[0][0]:
        if monotonic_points[0][0] - query_mv > VOLTAGE_BUCKET_MV:
            return None
        return max(0, int(round(monotonic_points[0][1])))
    if query_mv > monotonic_points[-1][0]:
        if query_mv - monotonic_points[-1][0] > VOLTAGE_BUCKET_MV:
            return None
        return max(0, int(round(monotonic_points[-1][1])))

    for lower, upper in zip(monotonic_points, monotonic_points[1:]):
        lower_mv, lower_minutes = lower
        upper_mv, upper_minutes = upper
        if query_mv == lower_mv:
            return max(0, int(round(lower_minutes)))
        if lower_mv < query_mv <= upper_mv:
            gap_mv = upper_mv - lower_mv
            if gap_mv > MAX_INTERPOLATION_GAP_MV:
                return None
            if gap_mv == 0:
                return max(0, int(round(upper_minutes)))
            fraction = (query_mv - lower_mv) / gap_mv
            estimate = lower_minutes + fraction * (upper_minutes - lower_minutes)
            return max(0, int(round(estimate)))
    return max(0, int(round(monotonic_points[-1][1])))
