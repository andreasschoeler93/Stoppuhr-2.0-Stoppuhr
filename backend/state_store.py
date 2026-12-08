"""Redis persistence and demo-state isolation."""

import copy
import json
import uuid
from collections import defaultdict
from typing import Any, Final, Callable

from state_models import State

STATE_KEY: Final[str] = "STATE"
MODE_DEMO: Final[str] = "demo"
MODE_OFFICIAL: Final[str] = "official"
DEMO_LANE_COUNT: Final[int] = 10
DEMO_DATA_KEYS: Final[tuple[str, ...]] = (
    "results",
    "startcards",
    "startcards_per_run",
    "triggers_per_run",
    "finish_per_run",
    "finish_assign",
    "finish_parked",
    "finish_adopted",
    "current_run",
    "current_attempt",
    "run_finished_ts",
    "aborted_attempts",
    "abort_requests",
    "starter_trigger_receipts",
    "starter_stop_events",
    "stopped_by_starter",
    "starter_stop_ts",
    "run_done_event_ts",
    "start_deviation",
    "prestart_presses",
    "deferred_presses",
    "start_locked_until_ms",
    "unresolved_finish_presses",
    "unresolved_lane_presses",
    "reviewed_lane_presses",
    "ignored_trigger_receipts",
    "finish_resolution_receipts",
    "replay_pending_run",
)


def demo_startcards_for_run(run: int) -> list[dict[str, str]]:
    return [
        {
            "Lauf": str(run),
            "Bahn": str(lane),
            "Startnummer": str(1000 + lane),
            "Name": "Mustermann, Max",
            "Disziplin": "100 m Freistil",
        }
        for lane in range(1, DEMO_LANE_COUNT + 1)
    ]


def _ensure_demo_startcards(data: dict[str, Any], run: int) -> bool:
    startcards_per_run = data.get("startcards_per_run") or {}
    if any(startcards_per_run.values()):
        return False

    cards = demo_startcards_for_run(run)
    startcards = copy.deepcopy(data.get("startcards") or {})
    startcards.update(
        {
            "loaded": False,
            "row_count": len(cards),
            "rows": cards,
            "max_lane": DEMO_LANE_COUNT,
            "runs": [run],
            "synthetic": True,
        }
    )
    data["startcards"] = startcards
    data["startcards_per_run"] = {str(run): cards}
    return True


def default_state() -> State:
    return {
        "settings": {
            "startcards_base_url": "",
            "startcards_suffix": "/export/CSV/Startkarten.csv",
            "auto_next_run_s": "10",
            "stop_lockout_s": "5",
            "shutdown_grace_s": "10",
            "starter_is_finish": "0",
            "low_battery_pct": "10",
            "low_battery_min": "5",
            "battery_shutdown_mv": "3300",
            "battery_zero_mv": "3300",
            "battery_full_mv": "4000",
            "taster_sounds": "1",
        },
        "shutdown_until_ms": 0,
        "start_locked_until_ms": 0,
        "startcards": {
            "loaded": False,
            "last_fetch_ts": None,
            "row_count": 0,
            "rows": [],
            "last_error": None,
            "source_url": None,
            "max_lane": 0,
            "runs": [],
        },
        "tasters": [],
        "results": {},
        "assignments": {"mapping": {}, "pending": {}, "last_update_ts": None},
        "vitals": {},
        "battery_calibrations": {},
        "startcards_per_run": defaultdict(list),
        "triggers_per_run": {},
        "current_run": 1,
        "current_attempt": 1,
        "aborted_attempts": [],
        "abort_requests": {},
        "starter_trigger_receipts": {},
        "charger_manual_wake": None,
        "charger_manual_wake_results": [],
        "operating_mode": MODE_OFFICIAL,
        "mode_session_id": uuid.uuid4().hex,
        "release_notice_id": None,
        "mode_protocol_enforced": False,
        "mode_acknowledgements": {},
    }


def new_demo_data(state: State) -> dict[str, Any]:
    empty = default_state()
    data = {key: copy.deepcopy(empty.get(key)) for key in DEMO_DATA_KEYS}
    data["startcards"] = copy.deepcopy(state.get("startcards") or {})
    data["startcards_per_run"] = copy.deepcopy(state.get("startcards_per_run") or {})
    available_runs = sorted(
        int(run) for run, cards in data["startcards_per_run"].items()
        if str(run).isdigit() and cards
    )
    data["current_run"] = available_runs[0] if available_runs else int(state.get("current_run") or 1)
    data["demo_round"] = 1
    _ensure_demo_startcards(data, int(data["current_run"] or 1))
    return data


def demo_state_view(root: State, save: Callable[[State], None]) -> State:
    data = root.get("demo_data")
    if not isinstance(data, dict) or data.get("session_id") != root.get("mode_session_id"):
        data = new_demo_data(root)
        data["session_id"] = root.get("mode_session_id")
        root["demo_data"] = data
        save(root)
    elif _ensure_demo_startcards(
        data, int(data.get("current_run") or root.get("current_run") or 1)
    ):
        data["session_id"] = root.get("mode_session_id")
        root["demo_data"] = data
        save(root)

    view = copy.deepcopy(root)
    for key in DEMO_DATA_KEYS:
        if key in data:
            view[key] = copy.deepcopy(data[key])
    view["operating_mode"] = MODE_DEMO
    view["demo_round"] = int(data.get("demo_round") or 1)
    view["_demo_root"] = root
    return view


def active_state(root: State, save: Callable[[State], None]) -> State:
    return demo_state_view(root, save) if root.get("operating_mode") == MODE_DEMO else root


def first_available_run(state: State) -> int:
    runs = sorted(
        int(run) for run, cards in (state.get("startcards_per_run") or {}).items()
        if str(run).isdigit() and cards
    )
    return runs[0] if runs else 1


def load_state(redis_store: Any, save: Callable[[State], None]) -> State:
    stored = redis_store.get(STATE_KEY)
    if stored is None:
        state = default_state()
        state["operating_mode"] = MODE_DEMO
        state["demo_data"] = new_demo_data(state)
        state["demo_data"]["session_id"] = state["mode_session_id"]
        save(state)
        return state

    state = json.loads(stored)
    if "operating_mode" not in state:
        state["operating_mode"] = MODE_OFFICIAL
        state["mode_session_id"] = uuid.uuid4().hex
        state["mode_protocol_enforced"] = False
        state["mode_acknowledgements"] = {}
        save(state)
    elif state.get("operating_mode") == MODE_DEMO:
        data = state.get("demo_data")
        if not isinstance(data, dict) or data.get("session_id") != state.get("mode_session_id"):
            state["demo_data"] = new_demo_data(state)
            state["demo_data"]["session_id"] = state["mode_session_id"]
            save(state)
    return state


def save_state(redis_store: Any, state: State, notify: Callable[[], None]) -> None:
    demo_root = state.get("_demo_root")
    if demo_root is not None:
        data = demo_root.get("demo_data") or {}
        for key in DEMO_DATA_KEYS:
            if key in state:
                data[key] = copy.deepcopy(state[key])
        data["session_id"] = demo_root.get("mode_session_id")
        data["demo_round"] = int(state.get("demo_round") or 1)
        demo_root["demo_data"] = data
        demo_root["assignments"] = copy.deepcopy(state.get("assignments") or {})
        redis_store.set(STATE_KEY, json.dumps(demo_root))
        notify()
        return
    redis_store.set(STATE_KEY, json.dumps(state))
    notify()
