import unittest

import vitals_history


class FakeRedis:
    def __init__(self):
        self.lists = {}

    def pipeline(self):
        return self

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)

    def ltrim(self, key, start, end):
        self.lists[key] = self.lists[key][start:] if start < 0 else self.lists[key]

    def execute(self):
        return []

    def lrange(self, key, start, end):
        return list(self.lists.get(key, []))

    def lindex(self, key, index):
        values = self.lists.get(key, [])
        return values[index] if values else None


class VitalsHistoryTest(unittest.TestCase):
    def test_add_and_filter(self):
        r = FakeRedis()
        vitals_history.add(r, "AA", 1000, {"battery": 80, "vbat": 3.9, "temp": 21.5, "humidity": 40, "rssi": -60})
        vitals_history.add(r, "AA", 2000, {"battery": None, "temp": "x"})
        self.assertEqual(len(vitals_history.history(r, "AA")), 2)
        pts = vitals_history.history(r, "AA", since_ms=1500)
        self.assertEqual(pts, [[2000, None, None, None, None, None]])
        self.assertEqual(vitals_history.history(r, "BB"), [])

    def test_battery_remaining_estimate_uses_recent_voltage_drop(self):
        r = FakeRedis()
        now = 5_000_000
        interval = 5 * 60 * 1000
        for i in range(18):
            ts = now - (17 - i) * interval
            vitals_history.add(
                r, "AA", ts,
                {"battery": 80, "vbat": 4.1 - i * 0.005},
            )

        estimate = vitals_history.estimate_battery_remaining_minutes(r, "AA", 3300, now)
        self.assertAlmostEqual(estimate, 715, delta=5)

    def test_battery_remaining_estimate_is_absent_without_discharge_trend(self):
        r = FakeRedis()
        now = 5_000_000
        interval = 5 * 60 * 1000
        for i in range(18):
            ts = now - (17 - i) * interval
            vitals_history.add(r, "AA", ts, {"battery": 80, "vbat": 4.0})

        self.assertIsNone(vitals_history.estimate_battery_remaining_minutes(r, "AA", 3300, now))
        self.assertIsNone(vitals_history.estimate_battery_remaining_minutes(r, "AA", 0, now))

        short = FakeRedis()
        for i in range(5):
            ts = now - (4 - i) * interval
            vitals_history.add(short, "AA", ts, {"battery": 80, "vbat": 4.1 - i * 0.02})
        self.assertIsNone(
            vitals_history.estimate_battery_remaining_minutes(short, "AA", 3300, now)
        )

    def test_battery_remaining_estimate_reports_reached_cutoff(self):
        r = FakeRedis()
        now = 5_000_000
        vitals_history.add(r, "AA", now, {"battery": 5, "vbat": 3.29})

        self.assertEqual(vitals_history.estimate_battery_remaining_minutes(r, "AA", 3300, now), 0)

    def test_clock_offset_history_stores_measured_and_applied_values(self):
        r = FakeRedis()
        vitals_history.add_clock_offset(r, "AA", 1000, 440, 440)
        vitals_history.add_clock_offset(r, "AA", 2000, 900, 440)

        self.assertEqual(
            vitals_history.clock_offset_history(r, "AA", since_ms=1500),
            [[2000, 900, 440]],
        )

    def test_limit(self):
        r = FakeRedis()
        for i in range(vitals_history.MAX_POINTS + 5):
            vitals_history.add(r, "AA", i, {"battery": 1})
        self.assertEqual(len(r.lists[vitals_history.KEY_PREFIX + "AA"]), vitals_history.MAX_POINTS)

    def test_starts(self):
        r = FakeRedis()
        vitals_history.add_start(r, 1000, "5")
        vitals_history.add_start(r, 2000, "5/2")
        self.assertEqual(vitals_history.starts(r, 1500), [[2000, "5/2"]])
        self.assertEqual(len(vitals_history.starts(r)), 2)

    def test_pi_history(self):
        r = FakeRedis()
        vitals_history.add_pi(r, "Koffer-Pi", 1000, {"cpu_temp": 55.0, "cpu_percent": 12, "mem_percent": 30})
        vitals_history.add_pi(r, "Koffer-Pi", 2000, {"cpu_temp": None})
        self.assertEqual(vitals_history.history_pi(r, "Koffer-Pi", 1500), [[2000, None, None, None]])
        self.assertEqual(len(vitals_history.history_pi(r, "Koffer-Pi")), 2)
        self.assertEqual(vitals_history.history_pi(r, "Bad-Pi"), [])
        self.assertEqual(vitals_history.latest_pi(r, "Koffer-Pi"), [2000, None, None, None])
        self.assertIsNone(vitals_history.latest_pi(r, "Bad-Pi"))

    def test_latest_pi_ignores_malformed_points(self):
        r = FakeRedis()
        r.rpush(vitals_history.PI_PREFIX + "Bad-Pi", "not-json")
        self.assertIsNone(vitals_history.latest_pi(r, "Bad-Pi"))

    def test_charger_history(self):
        r = FakeRedis()
        vitals_history.add_charger(r, 1000, {"temp": 24.5, "humidity": 40})
        vitals_history.add_charger(r, 2000, {"temp": None, "humidity": "x"})
        self.assertEqual(vitals_history.history_charger(r, 1500), [[2000, None, None, None]])
        self.assertEqual(len(vitals_history.history_charger(r)), 2)

    def test_charger_history_legacy_and_current(self):
        r = FakeRedis()
        r.rpush(vitals_history.CHARGER_KEY, '[1000,24.5,40]')
        vitals_history.add_charger(r, 2000, {"temp": 25, "current_a": 0.42})
        vitals_history.add_charger(r, 3000, {"current_a": None})
        self.assertEqual(vitals_history.history_charger(r), [
            [1000, 24.5, 40, None], [2000, 25.0, None, 0.42], [3000, None, None, None],
        ])

    def test_errors_ignored(self):
        vitals_history.add(object(), "AA", 1, {})
        self.assertEqual(vitals_history.history(object(), "AA"), [])
        vitals_history.add_charger(object(), 1, {})
        self.assertEqual(vitals_history.history_charger(object()), [])


if __name__ == "__main__":
    unittest.main()
