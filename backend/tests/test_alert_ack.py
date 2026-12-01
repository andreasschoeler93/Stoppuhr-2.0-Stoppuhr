import json
import unittest
from unittest.mock import patch

import app as stopwatch


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value


class AlertAckTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        old_secret = stopwatch.app.secret_key
        stopwatch.app.secret_key = "alert-test-secret"
        self.addCleanup(setattr, stopwatch.app, "secret_key", old_secret)
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.addCleanup(stopwatch.app.config.pop, "AUTH_DISABLED", None)
        patcher = patch.object(stopwatch, "redis_store", self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = stopwatch.app.test_client()

    def report(self, yellow, red, now=None):
        with patch.object(stopwatch, "_system_alert_texts", return_value=(yellow, red)):
            if now is None:
                response = self.client.post("/api/alert-state", json={})
            else:
                with patch.object(stopwatch, "now_ms", return_value=now):
                    response = self.client.post("/api/alert-state", json={})
        self.assertEqual(response.status_code, 200)
        return json.loads(self.redis.data[stopwatch.ALERT_STATE_KEY])

    def test_changing_values_do_not_create_new_warnings(self):
        initial = self.report(
            ["Taster H: WLAN-Signal auffällig (-76 dBm)."],
            ["Taster I: Akku kritisch (4 %)."],
        )
        updated = self.report(
            ["Taster H: WLAN-Signal auffällig (-75 dBm)."],
            ["Taster I: Akku kritisch (3 %)."],
        )
        self.assertEqual((initial["yellow_seq"], initial["red_seq"]), (1, 1))
        self.assertEqual((updated["yellow_seq"], updated["red_seq"]), (1, 1))
        with patch.object(stopwatch, "now_ms", return_value=updated["ts"]):
            config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual((config["red_on"], config["red_seq"]), (1, 1))

    def test_new_warning_reappearance_and_severity_change_increment_sequences(self):
        self.report(
            ["Taster H: WLAN-Signal auffällig (-76 dBm)."], ["Taster I: Akku kritisch (4 %)."],
        )
        added = self.report(
            ["Taster H: WLAN-Signal auffällig (-75 dBm).", "Taster J: Akku auffällig (30 %)."],
            ["Taster I: Akku kritisch (3 %).", "Taster K: Akku kritisch (5 %)."],
        )
        self.assertEqual((added["yellow_seq"], added["red_seq"]), (2, 2))
        self.report([], ["Taster I: Akku kritisch (2 %)."])
        again = self.report(["Taster H: WLAN-Signal auffällig (-77 dBm)."], [
            "Taster I: Akku kritisch (2 %).", "Taster J: Akku kritisch (8 %).",
        ])
        self.assertEqual((again["yellow_seq"], again["red_seq"]), (3, 3))

    def test_charger_offline_duration_does_not_change_identity(self):
        self.report(["Ladekoffer meldet sich nicht (zuletzt vor 1 Min.)."], [])
        state = self.report(["Ladekoffer meldet sich nicht (zuletzt vor 2 Min.)."], [])
        self.assertEqual(state["yellow_seq"], 1)

    def test_mute_one_warning_preserves_other_and_new_occurrences(self):
        red_a = "Taster I: Akku kritisch (4 %)."
        red_b = "Taster K: Akku kritisch (5 %)."
        now = 1_000_000
        self.report([], [red_a, red_b], now)
        with patch.object(stopwatch, "now_ms", return_value=now + 1):
            response = self.client.post("/api/alert-state/mute", json={"alert": red_a})
        self.assertEqual(response.status_code, 200)
        state = self.report([], ["Taster I: Akku kritisch (3 %).", red_b], now + 2)
        self.assertEqual(state["red_muted"], ["Taster I: Akku kritisch."])
        self.assertTrue(state["red"])
        with patch.object(stopwatch, "now_ms", return_value=now + 3):
            response = self.client.post("/api/alert-state/mute", json={"alert": red_b})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(json.loads(self.redis.data[stopwatch.ALERT_STATE_KEY])["red"])
        self.report([], [], now + 4)
        state = self.report([], [red_a], now + 5)
        self.assertEqual(
            state["red_muted"], ["Taster I: Akku kritisch.", "Taster K: Akku kritisch."]
        )
        self.assertFalse(state["red"])
        self.report([], [], now + stopwatch.ALERT_REPEAT_MUTE_MS + 10)
        expired = self.report([], [red_a], now + stopwatch.ALERT_REPEAT_MUTE_MS + 11)
        self.assertEqual(expired["red_muted"], [])
        self.assertTrue(expired["red"])

    def test_visual_alerts_are_independent_of_sound_and_mute(self):
        state = self.report(["Gelbe Meldung"], ["Rote Meldung"])
        settings = stopwatch._default_state()
        settings["settings"]["alert_beep_yellow"] = "0"
        settings["settings"]["alert_beep_red"] = "0"
        with patch.object(stopwatch, "now_ms", return_value=state["ts"]):
            config = stopwatch._beep_config(settings)
        self.assertEqual((config["yellow_on"], config["red_on"]), (0, 0))
        self.assertEqual(config["visual_fresh"], 1)
        self.assertEqual((config["visual_yellow_on"], config["visual_red_on"]), (1, 1))

        self.client.post("/api/alert-state/mute", json={"alert": "Gelbe Meldung", "level": "warning"})
        self.client.post("/api/alert-state/mute", json={"alert": "Rote Meldung"})
        settings = stopwatch._default_state()
        with patch.object(stopwatch, "now_ms", return_value=state["ts"]):
            config = stopwatch._beep_config(settings)
        self.assertEqual((config["yellow_on"], config["red_on"]), (0, 0))
        self.assertEqual((config["visual_yellow_on"], config["visual_red_on"]), (1, 1))
        with patch.object(stopwatch, "now_ms", return_value=state["ts"] + 30_001):
            config = stopwatch._beep_config(settings)
        self.assertEqual(config["visual_fresh"], 0)
        self.assertEqual((config["visual_yellow_on"], config["visual_red_on"]), (0, 0))

    def test_mute_one_yellow_preserves_new_warnings_and_reappearance(self):
        yellow_a = "Taster H: WLAN-Signal auffällig (-76 dBm)."
        yellow_a_updated = "Taster H: WLAN-Signal auffällig (-75 dBm)."
        yellow_b = "Taster J: Akku auffällig (30 %)."
        now = 2_000_000
        initial = self.report([yellow_a], [], now)
        with patch.object(stopwatch, "now_ms", return_value=now + 1):
            response = self.client.post(
                "/api/alert-state/mute", json={"alert": yellow_a, "level": "warning"}
            )
        self.assertEqual(response.status_code, 200)
        with patch.object(stopwatch, "now_ms", return_value=initial["ts"]):
            config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual(config["yellow_on"], 0)

        updated = self.report([yellow_a_updated, yellow_b], [], now + 2)
        self.assertEqual(updated["yellow_muted"], ["Taster H: WLAN-Signal auffällig."])
        self.assertEqual(updated["yellow_seq"], 2)
        with patch.object(
            stopwatch, "_system_alert_texts", return_value=([yellow_a_updated, yellow_b], [])
        ), patch.object(stopwatch, "now_ms", return_value=updated["ts"]):
            response = self.client.post("/api/alert-state", json={})
        self.assertEqual(response.get_json()["yellow_muted_texts"], [yellow_a_updated])
        with patch.object(stopwatch, "now_ms", return_value=updated["ts"]):
            config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual(config["yellow_on"], 1)

        self.report([], [], now + 3)
        again = self.report([yellow_a], [], now + 4)
        self.assertEqual(again["yellow_muted"], ["Taster H: WLAN-Signal auffällig."])
        self.assertEqual(again["yellow_seq"], 3)
        with patch.object(stopwatch, "now_ms", return_value=again["ts"]):
            config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual(config["yellow_on"], 0)
        self.report([], [], now + stopwatch.ALERT_REPEAT_MUTE_MS + 2)
        expired = self.report([yellow_a], [], now + stopwatch.ALERT_REPEAT_MUTE_MS + 3)
        self.assertEqual(expired["yellow_muted"], [])
        with patch.object(stopwatch, "now_ms", return_value=expired["ts"]):
            config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual(config["yellow_on"], 1)

    def test_local_fault_mask_and_reject_stale_ack(self):
        temp = "Übertemperatur im Ladekoffer (44,2 °C)."
        mcp = "Ladeplatine: Baustein MCP23017 antwortet nicht, Ladestatus unsicher."
        self.report([], [temp, mcp])
        response = self.client.post("/api/alert-state/mute", json={"alert": temp})
        self.assertEqual(response.status_code, 200)
        config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual(config["local_mute"], 1)
        self.assertEqual(config["red_on"], 1)
        response = self.client.post("/api/alert-state/mute", json={"alert": mcp})
        self.assertEqual(response.status_code, 200)
        config = stopwatch._beep_config(stopwatch._default_state())
        self.assertEqual((config["local_mute"], config["red_on"]), (3, 0))
        with patch.object(stopwatch, "now_ms", return_value=stopwatch.now_ms() + 31_000):
            response = self.client.post("/api/alert-state/mute", json={"alert": mcp})
            self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()
