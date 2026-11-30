import copy
import unittest
from unittest.mock import patch

import app as stopwatch


class BatterySettingsTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.addCleanup(stopwatch.app.config.pop, "AUTH_DISABLED", None)
        old_secret = stopwatch.app.secret_key
        stopwatch.app.secret_key = "battery-test-secret"
        self.addCleanup(setattr, stopwatch.app, "secret_key", old_secret)
        load = patch.object(stopwatch, "load_state", side_effect=lambda: copy.deepcopy(self.state))
        save = patch.object(stopwatch, "save_state", side_effect=lambda state: self.state.update(copy.deepcopy(state)))
        load.start()
        save.start()
        no_ota = patch.object(stopwatch, "_load_ota", return_value=None)
        no_ota.start()
        self.addCleanup(load.stop)
        self.addCleanup(save.stop)
        self.addCleanup(no_ota.stop)
        self.client = stopwatch.app.test_client()

    def test_defaults_and_legacy_state_are_sent_to_tasters(self):
        del self.state["settings"]["battery_zero_mv"]
        del self.state["settings"]["battery_full_mv"]
        del self.state["settings"]["battery_shutdown_mv"]
        response = self.client.get("/api/display?mac=AA")
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json["battery_zero_mv"], response.json["battery_full_mv"]), (3300, 4000))
        self.assertEqual(response.json["battery_shutdown_mv"], 3300)

    def test_save_and_deliver_limits(self):
        response = self.client.post("/api/settings", json={"battery_zero_mv": 3200, "battery_full_mv": 4100})
        self.assertEqual(response.status_code, 200)
        settings = self.client.get("/api/settings").json
        self.assertEqual((settings["battery_zero_mv"], settings["battery_full_mv"]), ("3200", "4100"))
        display = self.client.get("/api/display?mac=AA").json
        self.assertEqual((display["battery_zero_mv"], display["battery_full_mv"]), (3200, 4100))
        self.assertEqual(self.client.post("/api/settings", json={"battery_full_mv": 4200}).status_code, 200)
        self.assertEqual(self.client.get("/api/display?mac=AA").json["battery_zero_mv"], 3200)

    def test_invalid_values_do_not_save_any_settings(self):
        for zero, full in [(2490, 4000), (3300, 4510), (4000, 4000), (4010, 4000),
                           (3900, 3990), (3301, 4000), ("NaN", 4000), (True, 4000)]:
            with self.subTest(zero=zero, full=full):
                old = copy.deepcopy(self.state)
                response = self.client.post("/api/settings", json={
                    "battery_zero_mv": zero, "battery_full_mv": full, "low_battery_pct": 15,
                })
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.state, old)

    def test_valid_extreme_range(self):
        response = self.client.post("/api/settings", json={"battery_zero_mv": 2500, "battery_full_mv": 4500})
        self.assertEqual(response.status_code, 200)

    def test_save_critical_shutdown_voltage_and_allow_disabling_it(self):
        response = self.client.post("/api/settings", json={"battery_shutdown_mv": 3450})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["settings"]["battery_shutdown_mv"], "3450")
        self.assertEqual(self.client.get("/api/display?mac=AA").json["battery_shutdown_mv"], 3450)

        response = self.client.post("/api/settings", json={"battery_shutdown_mv": 0})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/display?mac=AA").json["battery_shutdown_mv"], 0)

    def test_invalid_critical_shutdown_voltage_is_rejected(self):
        for value in (2990, 4210, 3305, -1, "NaN", True):
            with self.subTest(value=value):
                old = copy.deepcopy(self.state)
                response = self.client.post("/api/settings", json={"battery_shutdown_mv": value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.state, old)

    def test_taster_status_includes_learned_time_to_shutdown(self):
        now = 5_000_000
        completed_at = now - 60_000
        self.state["tasters"] = [{"mac": "AA", "letter": "A"}]
        self.state["vitals"] = {
            "AA": {"ts": now, "battery": 80, "vbat": 4.015},
        }
        self.state["battery_calibrations"] = {"AA": {"cycles": [{
            "started_at": completed_at - 120 * 60_000,
            "completed_at": completed_at,
            "shutdown_mv": 3300,
            "samples": [
                [completed_at - 120 * 60_000, 4.2],
                [completed_at - 100 * 60_000, 4.1],
                [completed_at - 80 * 60_000, 4.0],
                [completed_at - 60 * 60_000, 3.9],
                [completed_at - 40 * 60_000, 3.7],
                [completed_at - 20 * 60_000, 3.5],
                [completed_at, 3.3],
            ],
        }]}}

        with patch.object(stopwatch, "now_ms", return_value=now):
            taster = self.client.get("/api/taster").json["tasters"][0]

        self.assertEqual(taster["battery_shutdown_mv"], 3300)
        self.assertEqual(taster["battery_calibration"]["cycles_completed"], 1)
        self.assertGreater(taster["battery_remaining_min"], 70)
        self.assertLess(taster["battery_remaining_min"], 90)

    def test_battery_calibration_can_start_cancel_and_reset_for_a_taster(self):
        now = 5_000_000
        self.state["tasters"] = [{"mac": "AA", "letter": "A"}]
        self.state["vitals"] = {"AA": {"ts": now, "vbat": 4.2}}

        with patch.object(stopwatch, "now_ms", return_value=now):
            started = self.client.post(
                "/api/taster/battery-calibration", json={"mac": "AA", "action": "start"}
            )
            duplicate = self.client.post(
                "/api/taster/battery-calibration", json={"mac": "AA", "action": "start"}
            )
            cancelled = self.client.post(
                "/api/taster/battery-calibration", json={"mac": "AA", "action": "cancel"}
            )
            reset = self.client.post(
                "/api/taster/battery-calibration", json={"mac": "AA", "action": "reset"}
            )

        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.json["battery_calibration"]["active"], True)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json["battery_calibration"]["active"], False)
        self.assertEqual(reset.status_code, 200)
        self.assertNotIn("AA", self.state["battery_calibrations"])

    def test_vital_after_cutoff_reboot_completes_reference_cycle(self):
        started_at = 5_000_000
        cutoff_at = started_at + 30 * 60_000
        self.state["vitals"] = {
            "AA": {"ts": cutoff_at, "vbat": 3.3, "uptime_s": 1800},
        }
        self.state["battery_calibrations"] = {"AA": {"cycles": [], "active": {
            "started_at": started_at,
            "shutdown_mv": 3300,
            "samples": [
                [started_at + i * 5 * 60_000, 4.2 - i * 0.15]
                for i in range(7)
            ],
            "near_cutoff_ts": cutoff_at,
        }}}

        with patch.object(stopwatch, "now_ms", return_value=cutoff_at + 60_000), patch.object(
            stopwatch.vitals_history, "add"
        ):
            response = self.client.post("/api/vitals", json={
                "mac": "AA", "battery": 100, "vbat": 4.1, "uptime_s": 1,
            })

        self.assertEqual(response.status_code, 200)
        profile = self.state["battery_calibrations"]["AA"]
        self.assertEqual(len(profile["cycles"]), 1)
        self.assertNotIn("active", profile)
