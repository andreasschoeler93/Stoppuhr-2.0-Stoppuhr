import unittest

import battery_calibration


class BatteryCalibrationTests(unittest.TestCase):
    def test_completed_cycle_learns_remaining_time_per_voltage(self):
        profile = {"cycles": []}
        start = 1_000_000
        battery_calibration.start(profile, start, 4.2, 3300)
        previous = {"ts": start, "uptime_s": 0, "vbat": 4.2}

        for index in range(1, 14):
            current = {
                "ts": start + index * battery_calibration.SAMPLE_INTERVAL_MS,
                "uptime_s": index * battery_calibration.SAMPLE_INTERVAL_MS // 1000,
                "vbat": 4.2 - index * 0.07,
            }
            battery_calibration.record_vital(profile, previous, current, 3300, 30_000)
            previous = current

        self.assertTrue(battery_calibration.status(profile)["near_cutoff"])
        battery_calibration.record_vital(
            profile,
            previous,
            {"ts": previous["ts"] + 60_000, "uptime_s": 1, "vbat": 4.1},
            3300,
            30_000,
        )

        self.assertEqual(battery_calibration.status(profile)["cycles_completed"], 1)
        self.assertFalse(battery_calibration.status(profile)["active"])
        self.assertEqual(profile["last_result"], "completed")
        estimate = battery_calibration.estimate_remaining_minutes(profile, 3.8, 3300)
        self.assertIsNotNone(estimate)
        self.assertGreater(estimate, 0)
        self.assertIsNone(battery_calibration.estimate_remaining_minutes(profile, 3.8, 3400))

    def test_estimate_is_unavailable_without_a_completed_reference_cycle(self):
        self.assertIsNone(battery_calibration.estimate_remaining_minutes({}, 4.0, 3300))

    def test_restart_before_cutoff_discards_incomplete_cycle(self):
        profile = {"cycles": []}
        start = 1_000_000
        battery_calibration.start(profile, start, 4.2, 3300)
        battery_calibration.record_vital(
            profile,
            {"ts": start, "uptime_s": 1, "vbat": 4.2},
            {"ts": start + 60_000, "uptime_s": 61, "vbat": 4.1},
            3300,
            30_000,
        )
        battery_calibration.record_vital(
            profile,
            {"ts": start + 60_000, "uptime_s": 61, "vbat": 4.1},
            {"ts": start + 120_000, "uptime_s": 1, "vbat": 4.2},
            3300,
            30_000,
        )

        self.assertFalse(battery_calibration.status(profile)["active"])
        self.assertEqual(profile["cycles"], [])
        self.assertEqual(profile["last_result"], "interrupted")

    def test_network_gap_does_not_finish_cycle_when_uptime_continues(self):
        profile = {"cycles": []}
        start = 1_000_000
        battery_calibration.start(profile, start, 4.2, 3300)
        previous = {"ts": start, "uptime_s": 0, "vbat": 4.2}

        for index in range(1, 10):
            current = {
                "ts": start + index * battery_calibration.SAMPLE_INTERVAL_MS,
                "uptime_s": index * battery_calibration.SAMPLE_INTERVAL_MS // 1000,
                "vbat": 4.2 - index * 0.1,
            }
            battery_calibration.record_vital(profile, previous, current, 3300, 30_000)
            previous = current

        battery_calibration.record_vital(
            profile,
            previous,
            {
                "ts": previous["ts"] + 60_000,
                "uptime_s": previous["uptime_s"] + 60,
                "vbat": 3.5,
            },
            3300,
            30_000,
        )

        self.assertTrue(battery_calibration.status(profile)["active"])
        self.assertEqual(profile["cycles"], [])

    def test_changing_shutdown_voltage_cancels_active_reference(self):
        profile = {"cycles": []}
        battery_calibration.start(profile, 1_000_000, 4.2, 3300)

        battery_calibration.record_vital(
            profile,
            {"ts": 1_000_000, "uptime_s": 1, "vbat": 4.2},
            {"ts": 1_010_000, "uptime_s": 11, "vbat": 4.19},
            3400,
            30_000,
        )

        self.assertFalse(battery_calibration.status(profile)["active"])
        self.assertEqual(profile["last_result"], "cutoff_changed")


if __name__ == "__main__":
    unittest.main()
