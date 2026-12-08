"""Typed structures shared by backend state storage and API handlers."""

from dataclasses import dataclass
from typing import Any, NotRequired, Optional, TypedDict


class Vital(TypedDict):
    battery: float
    battery_raw: NotRequired[float]
    temp: float
    humidity: float
    ts: int
    vbat: Optional[float]
    rssi: Optional[int]
    fw: Optional[str]
    uptime_s: Optional[int]
    ssid: Optional[str]
    wv: Optional[int]
    clock_synced: bool
    clock_sync_age_ms: Optional[int]
    online_since: NotRequired[int]
    trigger_rejected: NotRequired[bool]
    trigger_rejection_seen: NotRequired[bool]


class Taster(TypedDict, total=False):
    letter: Optional[str]
    name: str
    mac: str
    ts: int
    stopwatch_ms: Optional[int]
    fw: str
    mode_protocol: int


class PressEvent(TypedDict):
    ts: int
    mac: str
    trigger_id: NotRequired[str]


class UnresolvedFinish(PressEvent):
    id: str
    review_history: NotRequired[list[dict[str, Any]]]


@dataclass(slots=True)
class Startcard:
    startnummer: str
    name: str
    nachname: str
    vorname: str
    jahrgang: Optional[int]
    gliederung: str
    q_gld: str
    altersklasse: str
    geschlecht: str
    bemerkung: str
    disziplin: str
    wettkampf: str
    lauf: int
    bahn: int
    runde: str


class State(TypedDict):
    settings: dict[str, str]
    shutdown_until_ms: int
    start_locked_until_ms: int
    startcards: dict[str, Any]
    tasters: list[Taster]
    vitals: dict[str, Vital]
    current_run: int
    current_attempt: int
    aborted_attempts: list[str]
    abort_requests: dict[str, Any]
    starter_trigger_receipts: dict[str, Any]
    unresolved_finish_presses: NotRequired[list[UnresolvedFinish]]
    unresolved_lane_presses: NotRequired[list[dict[str, Any]]]
    reviewed_lane_presses: NotRequired[list[dict[str, Any]]]
    ignored_trigger_receipts: NotRequired[dict[str, dict[str, dict[str, Any]]]]
    replay_pending_run: NotRequired[Optional[str]]
    finish_resolution_receipts: NotRequired[dict[str, dict[str, Any]]]
    results: dict[int, Any]
    assignments: dict[str, Any]
    startcards_per_run: dict[str, list[Startcard]]
    triggers_per_run: dict[str, dict[str, PressEvent]]
    charger_manual_wake: Optional[dict[str, Any]]
    charger_manual_wake_results: list[dict[str, Any]]
    run_finished_ts: NotRequired[Optional[int]]
    finish_adopted: NotRequired[dict[str, Any]]
    competition_since_ms: NotRequired[int]
    finish_per_run: NotRequired[dict[str, list[dict[str, Any]]]]
    finish_assign: NotRequired[dict[str, dict[str, int]]]
    finish_parked: NotRequired[dict[str, list[int]]]
    stopped_by_starter: NotRequired[list[str]]
    starter_stop_ts: NotRequired[dict[str, int]]
    starter_stop_events: NotRequired[dict[str, dict[str, Any]]]
    run_done_event_ts: NotRequired[dict[str, int]]
    start_deviation: NotRequired[dict[str, dict[str, int]]]
    prestart_presses: NotRequired[dict[str, dict[str, int]]]
    deferred_presses: NotRequired[list[dict[str, Any]]]
    sleep_until: NotRequired[dict[str, int]]
    battery_calibrations: NotRequired[dict[str, dict[str, Any]]]
    operating_mode: NotRequired[str]
    mode_session_id: NotRequired[str]
    release_notice_id: NotRequired[Optional[str]]
    mode_protocol_enforced: NotRequired[bool]
    mode_acknowledgements: NotRequired[dict[str, dict[str, Any]]]
    demo_data: NotRequired[dict[str, Any]]
    demo_round: NotRequired[int]
    _demo_root: NotRequired["State"]
