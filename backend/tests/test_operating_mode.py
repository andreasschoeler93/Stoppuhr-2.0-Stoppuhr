import copy
import json
import unittest
from unittest.mock import patch

import app as stopwatch


class OperatingModeTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        self.state["operating_mode"] = stopwatch.MODE_DEMO
        self.state["mode_session_id"] = "demo-session"
        self.state["startcards"]["loaded"] = True
        self.state["startcards_per_run"] = {
            "1": [{"Bahn": "1", "Name": "Ada", "Disziplin": "100 m"}],
            "2": [{"Bahn": "1", "Name": "Grace", "Disziplin": "200 m"}],
        }
        self.state["current_run"] = 1
        self.state["assignments"]["mapping"] = {"starter": "AA", "1": "BB"}
        self.state["tasters"] = [
            {"mac": "AA", "letter": "A", "mode_protocol": 1},
            {"mac": "BB", "letter": "B", "mode_protocol": 1},
            {"mac": "CC", "letter": "C", "mode_protocol": 1},
        ]
        self.state["vitals"] = {
            mac: {"ts": 10_000} for mac in ("AA", "BB", "CC")
        }
        self.state["demo_data"] = stopwatch._new_demo_data(self.state)
        self.state["demo_data"]["session_id"] = self.state["mode_session_id"]
        self.state["results"] = {"official": {"1": "unchanged"}}

        old_secret = stopwatch.app.secret_key
        stopwatch.app.secret_key = "operating-mode-test-secret"
        self.addCleanup(setattr, stopwatch.app, "secret_key", old_secret)
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.addCleanup(stopwatch.app.config.pop, "AUTH_DISABLED", None)
        self.client = stopwatch.app.test_client()

        self.load_state = patch.object(
            stopwatch, "load_state", side_effect=lambda: copy.deepcopy(self.state)
        )
        self.save_state = patch.object(stopwatch, "save_state", side_effect=self._save_state)
        self.load_state.start()
        self.save_state.start()
        self.addCleanup(self.load_state.stop)
        self.addCleanup(self.save_state.stop)

    def _save_state(self, state):
        root = state.get("_demo_root")
        if root is not None:
            data = root.setdefault("demo_data", {})
            for key in stopwatch.DEMO_DATA_KEYS:
                if key in state:
                    data[key] = copy.deepcopy(state[key])
            data["session_id"] = root.get("mode_session_id")
            data["demo_round"] = int(state.get("demo_round") or 1)
            root["demo_data"] = data
            root["assignments"] = copy.deepcopy(state.get("assignments") or {})
            self.state = copy.deepcopy(root)
        else:
            self.state = copy.deepcopy(state)

    def test_demo_trigger_changes_only_demo_data(self):
        response = self.client.post(
            "/api/triggers",
            json={
                "mac": "AA",
                "ts": 100_000,
                "trigger_id": "demo-trigger-1",
                "mode": "demo",
                "mode_session_id": "demo-session",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["press"]["run"], 1)
        self.assertEqual(self.state["results"], {"official": {"1": "unchanged"}})
        self.assertEqual(self.state["triggers_per_run"], {})
        self.assertIn("1", self.state["demo_data"]["triggers_per_run"])

    def test_stale_demo_trigger_is_ignored_after_release(self):
        self.state.update({
            "operating_mode": stopwatch.MODE_OFFICIAL,
            "mode_session_id": "official-session",
            "mode_protocol_enforced": True,
            "triggers_per_run": {},
        })

        response = self.client.post(
            "/api/triggers",
            json={
                "mac": "AA",
                "ts": 100_000,
                "mode": "demo",
                "mode_session_id": "demo-session",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ignored"])
        self.assertEqual(self.state["triggers_per_run"], {})

    def test_demo_round_cycles_runs_without_advancing_official_run(self):
        view = stopwatch._demo_state_view(copy.deepcopy(self.state))
        view["current_run"] = 2
        view["run_finished_ts"] = 10_000

        stopwatch._advance_run(view)

        self.assertEqual(self.state["current_run"], 1)
        self.assertEqual(self.state["demo_data"]["current_run"], 1)
        self.assertEqual(self.state["demo_data"]["demo_round"], 2)
        self.assertEqual(self.state["results"], {"official": {"1": "unchanged"}})

    def _set_demo_without_startcards(self):
        self.state["startcards"] = copy.deepcopy(stopwatch._default_state()["startcards"])
        self.state["startcards_per_run"] = {}
        self.state["demo_data"] = stopwatch._new_demo_data(self.state)
        self.state["demo_data"]["session_id"] = self.state["mode_session_id"]

    def test_demo_without_startcards_exposes_fictional_lanes_and_keeps_assignments(self):
        self._set_demo_without_startcards()

        startcards = self.client.get("/api/startcards")
        mapping = self.client.get("/api/mapping")
        with patch.object(stopwatch, "_maybe_advance_run", return_value=True), patch.object(
            stopwatch, "_ota_offer_for", return_value={}
        ), patch.object(stopwatch, "_wifi_offer_for", return_value={}):
            display = self.client.get("/api/display", query_string={"mac": "BB"})

        self.assertEqual(startcards.status_code, 200)
        self.assertTrue(startcards.json["synthetic"])
        self.assertEqual(startcards.json["max_lane"], 1)
        self.assertEqual(startcards.json["synthetic_lanes"], [1])
        self.assertEqual(len(startcards.json["rows"]), 1)
        self.assertEqual(startcards.json["rows"][0]["Name"], "Mustermann, Max")
        self.assertEqual(mapping.status_code, 200)
        self.assertEqual(len(mapping.json["mapping"]), 10)
        self.assertEqual(mapping.json["mapping"]["1"]["mac"], "BB")
        self.assertNotIn(
            "BB", [taster["mac"] for taster in mapping.json["unmapped_taster"]]
        )
        self.assertEqual(display.status_code, 200)
        self.assertEqual(display.json["role"], "lane")
        self.assertEqual(display.json["name"], "Max Mustermann")
        self.assertEqual(display.json["max_lane"], 1)

    def test_synthetic_demo_lanes_follow_live_assignments(self):
        self._set_demo_without_startcards()
        self.state["assignments"]["mapping"]["3"] = "CC"

        startcards = self.client.get("/api/startcards")

        self.assertEqual(startcards.json["synthetic_lanes"], [1, 3])
        self.assertEqual(startcards.json["max_lane"], 3)
        self.assertEqual([row["Bahn"] for row in startcards.json["rows"]], ["1", "3"])

    def test_demo_race_shows_lane_stop_on_starter_without_official_result(self):
        self._set_demo_without_startcards()
        self.state["demo_data"]["run_done_event_ts"] = None
        start_ts = stopwatch.now_ms()
        payload = {"mode": "demo", "mode_session_id": "demo-session"}

        start = self.client.post(
            "/api/triggers", json={**payload, "mac": "AA", "ts": start_ts}
        )
        stop = self.client.post(
            "/api/triggers", json={**payload, "mac": "BB", "ts": start_ts + 6_000}
        )
        with patch.object(stopwatch, "_maybe_advance_run", return_value=True), patch.object(
            stopwatch, "_ota_offer_for", return_value={}
        ), patch.object(stopwatch, "_wifi_offer_for", return_value={}):
            starter_display = self.client.get(
                "/api/display", query_string={"mac": "AA"}
            )

        self.assertEqual(start.status_code, 200)
        self.assertEqual(stop.status_code, 200)
        self.assertTrue(self.state["demo_data"]["run_finished_ts"])
        self.assertEqual(self.state["demo_data"]["run_done_event_ts"]["1"], start_ts + 6_000)
        self.assertEqual(starter_display.status_code, 200)
        self.assertEqual(starter_display.json["role"], "starter")
        self.assertIn("1,s,6000", starter_display.json["lanes"])
        self.assertEqual(self.state["results"], {"official": {"1": "unchanged"}})
        self.assertEqual(self.state["triggers_per_run"], {})

    def test_demo_without_assigned_lane_tasters_has_no_synthetic_lanes(self):
        self.state["assignments"]["mapping"] = {"starter": "AA"}
        self._set_demo_without_startcards()

        startcards = self.client.get("/api/startcards")

        self.assertEqual(startcards.json["synthetic_lanes"], [])
        self.assertEqual(startcards.json["max_lane"], 0)
        self.assertEqual(startcards.json["rows"], [])

    def test_synthetic_demo_runs_keep_counting_with_stable_names(self):
        self._set_demo_without_startcards()
        view = stopwatch._demo_state_view(copy.deepcopy(self.state))

        stopwatch._advance_run(view)
        next_view = stopwatch._demo_state_view(copy.deepcopy(self.state))
        stopwatch._advance_run(next_view)

        demo_data = self.state["demo_data"]
        self.assertEqual(demo_data["current_run"], 3)
        self.assertEqual(demo_data["demo_round"], 3)
        self.assertEqual(demo_data["startcards"]["runs"], [1, 2, 3])
        self.assertEqual(
            {card["Name"] for card in demo_data["startcards"]["rows"]},
            {"Mustermann, Max"},
        )
        self.assertEqual(self.state["current_run"], 1)
        self.assertEqual(self.state["results"], {"official": {"1": "unchanged"}})

    def test_manual_preselection_of_occupied_function_confirms_without_timing(self):
        preselect = self.client.post(
            "/api/taster/preselect",
            json={
                "mac": "CC",
                "lane": "1",
                "mode": "demo",
                "mode_session_id": "demo-session",
            },
        )
        self.assertEqual(preselect.status_code, 200)
        self.assertTrue(preselect.json["pending"])
        self.assertEqual(self.state["assignments"]["pending"], {"1": "CC"})

        confirmed = self.client.post(
            "/api/triggers",
            json={
                "mac": "CC",
                "ts": 100_000,
                "mode": "demo",
                "mode_session_id": "demo-session",
            },
        )

        self.assertEqual(confirmed.status_code, 200)
        self.assertTrue(confirmed.json["swapped"])
        self.assertEqual(self.state["assignments"]["mapping"]["1"], "CC")
        self.assertEqual(self.state["triggers_per_run"], {})
        self.assertEqual(self.state["demo_data"]["triggers_per_run"], {})

    def test_release_is_idempotent_and_starts_from_first_loaded_run(self):
        self.state["demo_data"]["triggers_per_run"] = {"1:1": {"starter": {"ts": 1}}}
        with patch.object(stopwatch, "now_ms", return_value=10_000):
            released = self.client.post(
                "/api/mode/release",
                json={"request_id": "release-1", "expected_session_id": "demo-session"},
            )
            duplicate = self.client.post(
                "/api/mode/release",
                json={"request_id": "release-1"},
            )

        self.assertEqual(released.status_code, 200)
        self.assertEqual(released.json["mode"], stopwatch.MODE_OFFICIAL)
        self.assertEqual(self.state["current_run"], 1)
        self.assertEqual(self.state["current_attempt"], 1)
        self.assertNotIn("demo_data", self.state)
        self.assertTrue(duplicate.json["duplicate"])
        self.assertEqual(
            duplicate.json["mode_session_id"], released.json["mode_session_id"]
        )
        self.assertEqual(self.state["results"], {})

    def test_mode_acknowledgement_is_reflected_in_device_status(self):
        self.state.update({
            "operating_mode": stopwatch.MODE_OFFICIAL,
            "mode_session_id": "official-session",
            "release_notice_id": "notice-1",
        })
        self.state["mode_acknowledgements"] = {}
        payload = {
            "mac": "AA",
            "mode_session_id": "official-session",
            "release_notice_id": "notice-1",
        }

        with patch.object(stopwatch, "now_ms", return_value=10_000):
            response = self.client.post("/api/mode/ack", json=payload)

        self.assertEqual(response.status_code, 200)
        status = stopwatch._mode_taster_status(self.state, 10_000)
        self.assertTrue(next(device for device in status if device["mac"] == "AA")["acknowledged"])

    def test_test_reset_touches_demo_run_without_changing_official_results(self):
        official_triggers = {"1": {"starter": {"ts": 500}}}
        demo_triggers = {"1": {"starter": {"ts": 1_000}}}
        self.state["triggers_per_run"] = copy.deepcopy(official_triggers)
        self.state["demo_data"]["triggers_per_run"] = copy.deepcopy(demo_triggers)

        response = self.client.post("/api/test/reset-run")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["triggers_per_run"], official_triggers)
        self.assertEqual(self.state["demo_data"]["triggers_per_run"], {})

    def test_ending_competition_is_rejected_during_demo(self):
        before = copy.deepcopy(self.state)

        response = self.client.post(
            "/api/competition/end",
            json={"name": "Demo", "shutdown_tasters": False},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.state, before)

    def test_new_state_starts_in_demo_and_legacy_state_stays_official(self):
        self.load_state.stop()
        try:
            with patch.object(stopwatch.redis_store, "get", return_value=None), patch.object(
                stopwatch, "save_state"
            ):
                new_state = stopwatch.load_state()

            self.assertEqual(new_state["operating_mode"], stopwatch.MODE_DEMO)
            self.assertEqual(
                new_state["demo_data"]["session_id"], new_state["mode_session_id"]
            )

            legacy = stopwatch._default_state()
            for key in (
                "operating_mode",
                "mode_session_id",
                "release_notice_id",
                "mode_protocol_enforced",
                "mode_acknowledgements",
            ):
                legacy.pop(key, None)
            with patch.object(
                stopwatch.redis_store, "get", return_value=json.dumps(legacy)
            ), patch.object(stopwatch, "save_state"):
                loaded_legacy = stopwatch.load_state()
        finally:
            self.load_state.start()

        self.assertEqual(loaded_legacy["operating_mode"], stopwatch.MODE_OFFICIAL)
        self.assertFalse(loaded_legacy["mode_protocol_enforced"])


if __name__ == "__main__":
    unittest.main()
