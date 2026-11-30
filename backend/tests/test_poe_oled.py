import unittest

import poe_oled


class PoeOledTests(unittest.TestCase):
    def test_status_lines_show_both_pis_and_application_state(self):
        lines = poe_oled.status_lines({
            "self": {"kind": "bad", "reachable": True, "stoppuhr_active": True},
            "peer": {"kind": "koffer", "reachable": True, "stoppuhr_active": False},
        })

        self.assertEqual(lines, ("BAD PI:ON APP:ON", "KOFFER PI:ON APP:OFF"))

    def test_unreachable_peer_is_distinct_from_stopped_application(self):
        lines = poe_oled.status_lines({
            "self": {"kind": "bad", "reachable": True, "stoppuhr_active": True},
            "peer": {"reachable": False},
        })

        self.assertEqual(lines[1], "KOFFER PI:OFF APP:--")

    def test_framebuffer_fits_the_oled_and_contains_rendered_pixels(self):
        frame = poe_oled.framebuffer(("BAD PI:ON APP:ON", "KOFFER PI:OFF APP:--"))

        self.assertEqual(len(frame), 128 * 32 // 8)
        self.assertTrue(any(frame))


if __name__ == "__main__":
    unittest.main()
