import copy
import json
import os
import unittest
from unittest.mock import patch

import app as stopwatch


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, nx=False, **_kwargs):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True


class InfoDisplayTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        self.redis = FakeRedis()
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.client = stopwatch.app.test_client()
        patches = [
            patch.object(stopwatch, "load_state", side_effect=lambda: copy.deepcopy(self.state)),
            patch.object(stopwatch, "save_state", side_effect=lambda state: self.state.update(copy.deepcopy(state))),
            patch.object(stopwatch, "redis_store", self.redis),
            patch.object(stopwatch, "_maybe_advance_run"),
            patch.object(stopwatch, "_state_change_token", return_value="1"),
            patch.object(stopwatch, "_load_ota", return_value=None),
            patch.object(stopwatch, "_load_wifi_cfg", return_value=None),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_info_display_includes_lane_states_pi_vitals_and_alerts(self):
        now = 1_800_000_000_000
        self.state["assignments"]["mapping"] = {
            stopwatch.INFO_KEY: "INFO",
            stopwatch.STARTER_KEY: "START",
            "1": "LANE1",
        }
        self.state["tasters"] = [
            {"mac": "INFO", "letter": "I"},
            {"mac": "START", "letter": "S"},
            {"mac": "LANE1", "letter": "A"},
        ]
        self.state["startcards_per_run"] = {"1": [{"Bahn": "1"}, {"Bahn": "2"}]}
        self.state["startcards"]["max_lane"] = 3
        self.state["triggers_per_run"] = {
            "1": {
                stopwatch.STARTER_KEY: {"ts": now - 5000},
                "1": {"ts": now - 1000},
            }
        }
        self.state["vitals"] = {
            "START": {"ts": now},
            "LANE1": {"ts": now - stopwatch.TASTER_ONLINE_TIMEOUT_MS - 1},
        }
        self.redis.set(stopwatch.ALERT_STATE_KEY, json.dumps({
            "ts": now,
            "red_alerts": ["Akku kritisch"],
            "red_muted": [],
            "yellow": ["WLAN schwach"],
            "yellow_muted": ["WLAN schwach"],
        }))

        with (
            patch.object(stopwatch, "now_ms", return_value=now),
            patch.dict(os.environ, {"ROLLE": "koffer", "PEER_IP": "192.0.2.2"}),
            patch.object(
                stopwatch.vitals_history,
                "latest_pi",
                side_effect=[
                    [now - 5000, 55.5, 12.4, 30.2],
                    [now - 45_000, 61.2, 20.0, 40.0],
                ],
            ),
        ):
            mapping = self.client.get("/api/mapping").get_json()
            display = self.client.get("/api/display?mac=INFO").get_json()

        self.assertEqual(mapping["info"]["mac"], "INFO")
        self.assertEqual(display["role"], "info")
        self.assertEqual(display["state"], "running")
        self.assertEqual(display["run"], 1)
        self.assertEqual(display["elapsed_ms"], 5000)
        self.assertEqual((display["info_lanes_done"], display["info_lanes_total"]), (1, 2))
        self.assertEqual(display["info_lane_count"], 3)
        self.assertEqual(display["lanes"], "1,s,4000;2,r,-1;3,i,-1")
        self.assertEqual((display["info_online_count"], display["info_device_count"]), (1, 2))
        self.assertEqual(display["info_pi_count"], 2)
        self.assertEqual(display["info_pi_1_name"], "Koffer-Pi")
        self.assertTrue(display["info_pi_1_online"])
        self.assertEqual(display["info_pi_1_age_s"], 5)
        self.assertEqual(display["info_pi_1_cpu_temp_x10"], 555)
        self.assertEqual(display["info_pi_1_cpu_percent"], 12)
        self.assertEqual(display["info_pi_1_mem_percent"], 30)
        self.assertFalse(display["info_pi_2_online"])
        self.assertEqual(display["info_pi_2_age_s"], 45)
        self.assertEqual(display["info_alert_count"], 1)
        self.assertEqual(display["info_alert_1"], "Akku kritisch")
        self.assertEqual(display["info_alert_level_1"], "danger")

    def test_assigning_info_replaces_occupied_role_without_a_first_press(self):
        self.state["assignments"]["mapping"][stopwatch.INFO_KEY] = "OLD"
        response = self.client.post("/api/assign", json={"mac": "NEW", "lane": stopwatch.INFO_KEY})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("pending", response.get_json())
        self.assertEqual(self.state["assignments"]["mapping"][stopwatch.INFO_KEY], "NEW")

    def test_info_assignment_is_rejected_on_the_bad_pi(self):
        with patch.dict(os.environ, {"ROLLE": "bad"}):
            response = self.client.post("/api/assign", json={"mac": "INFO", "lane": stopwatch.INFO_KEY})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(stopwatch.INFO_KEY, self.state["assignments"]["mapping"])

    def test_info_button_acknowledges_current_alerts_but_no_other_role_can_ack(self):
        self.state["assignments"]["mapping"][stopwatch.INFO_KEY] = "INFO"
        now = stopwatch.now_ms()
        self.redis.set(stopwatch.ALERT_STATE_KEY, json.dumps({
            "ts": now,
            "red": True,
            "red_alerts": ["Fehler A"],
            "red_muted": [],
            "yellow": ["Warnung B"],
            "yellow_muted": [],
        }))

        with patch.object(stopwatch, "now_ms", return_value=now):
            response = self.client.post("/api/display/acknowledge", json={"mac": "INFO"})
            forbidden = self.client.post("/api/display/acknowledge", json={"mac": "OTHER"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["acknowledged"], 2)
        self.assertEqual(forbidden.status_code, 403)
        state = json.loads(self.redis.get(stopwatch.ALERT_STATE_KEY))
        self.assertFalse(state["red"])
        self.assertEqual(state["red_muted"], ["Fehler A"])
        self.assertEqual(state["yellow_muted"], ["Warnung B"])
        expected_expiry = now + stopwatch.ALERT_REPEAT_MUTE_MS
        self.assertEqual(state["red_muted_until"], {"Fehler A": expected_expiry})
        self.assertEqual(state["yellow_muted_until"], {"Warnung B": expected_expiry})

    def test_info_button_cannot_generate_race_triggers(self):
        self.state["assignments"]["mapping"][stopwatch.INFO_KEY] = "INFO"
        response = self.client.post("/api/triggers", json={"mac": "INFO", "ts": 100})
        self.assertEqual(response.status_code, 409)

    def test_info_assignment_does_not_block_start_clock_sync(self):
        now = stopwatch.now_ms()
        self.state["assignments"]["mapping"] = {
            stopwatch.INFO_KEY: "INFO",
            stopwatch.STARTER_KEY: "START",
        }
        self.state["vitals"] = {
            "INFO": {"ts": now, "clock_synced": False},
            "START": {"ts": now, "clock_synced": True, "clock_sync_age_ms": 1000},
        }
        status = stopwatch._clock_sync_status(self.state, now)
        self.assertTrue(status["ready"])


if __name__ == "__main__":
    unittest.main()
