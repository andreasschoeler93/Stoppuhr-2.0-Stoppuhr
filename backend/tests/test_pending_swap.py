import copy
import unittest
from unittest.mock import patch

import app as stopwatch


class PendingSwapTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        self.state["assignments"]["mapping"] = {"1": "A"}
        self.state["startcards_per_run"] = {"1": [{"Bahn": "1", "Name": "X", "Disziplin": "D"}]}
        self.state["current_run"] = 1
        old_secret = stopwatch.app.secret_key
        stopwatch.app.secret_key = "pending-swap-test-secret"
        self.addCleanup(setattr, stopwatch.app, "secret_key", old_secret)
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.client = stopwatch.app.test_client()
        for name, fn in (
            ("load_state", lambda: copy.deepcopy(self.state)),
            ("save_state", lambda s: self.state.update(copy.deepcopy(s))),
            ("_load_ota", lambda: None),
        ):
            p = patch.object(stopwatch, name, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)
        no_starts = patch.object(stopwatch.vitals_history, "add_start")
        no_starts.start()
        self.addCleanup(no_starts.stop)

    def _assign(self, **extra):
        return self.client.post("/api/assign", json={"mac": "B", "lane": 1, **extra})

    def test_occupied_lane_only_marks_standby(self):
        resp = self._assign()
        self.assertTrue(resp.json["pending"])
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "A"})
        self.assertEqual(self.state["assignments"]["pending"], {"1": "B"})
        display = self.client.get("/api/display?mac=B").json
        self.assertEqual(display["role"], "none")
        self.assertEqual(display["pending_lane"], "1")

    def test_free_lane_is_assigned_immediately(self):
        resp = self.client.post("/api/assign", json={"mac": "B", "lane": 2})
        self.assertNotIn("pending", resp.json)
        self.assertEqual(self.state["assignments"]["mapping"]["2"], "B")

    def test_mobile_assignment_requires_a_registered_free_taster_and_free_role(self):
        self.state["tasters"] = [{"mac": "A"}, {"mac": "B"}, {"mac": "C"}]
        self.state["assignments"]["pending"] = {"3": "C"}
        cases = [
            {"mac": "B", "lane": 1},
            {"mac": "A", "lane": 2},
            {"mac": "C", "lane": 2},
            {"mac": "B", "lane": 3},
            {"mac": "missing", "lane": 2},
        ]
        before = copy.deepcopy(self.state["assignments"])
        for case in cases:
            with self.subTest(case=case):
                response = self.client.post("/api/assign", json={**case, "only_if_free": True})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.state["assignments"], before)
        response = self.client.post("/api/assign", json={
            "mac": "B", "lane": 2, "only_if_free": True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "A", "2": "B"})
        self.assertEqual(self.state["assignments"]["pending"], {"3": "C"})

    def test_mobile_change_respects_standby_and_rejects_stale_assignments(self):
        self.state["tasters"] = [{"mac": mac} for mac in ("A", "B", "C")]
        request = {
            "mac": "B", "lane": 1, "only_if_free": True,
            "expected_assignment": {"active": "A", "pending": None},
        }
        response = self.client.post("/api/assign", json=request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pending"])
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "A"})
        self.assertEqual(self.state["assignments"]["pending"], {"1": "B"})

        before = copy.deepcopy(self.state["assignments"])
        stale = {**request, "mac": "C"}
        self.assertEqual(self.client.post("/api/assign", json=stale).status_code, 409)
        self.assertEqual(self.state["assignments"], before)
        stale["expected_assignment"] = {"active": "A", "pending": "B"}
        self.assertEqual(self.client.post("/api/assign", json=stale).status_code, 200)
        self.assertEqual(self.state["assignments"]["pending"], {"1": "C"})
        self.assertEqual(stopwatch._try_pending_swap(self.state, "C"), "1")
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "C"})

        stale["expected_assignment"] = {"active": "A", "pending": "C"}
        self.assertEqual(self.client.post("/api/assign", json=stale).status_code, 409)
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "C"})

    def test_mobile_change_of_info_is_immediate_as_before(self):
        self.state["tasters"] = [{"mac": "A"}, {"mac": "B"}]
        self.state["assignments"]["mapping"] = {"info": "A"}
        response = self.client.post("/api/assign", json={
            "mac": "B", "lane": "info", "only_if_free": True,
            "expected_assignment": {"active": "A", "pending": None},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["assignments"]["mapping"], {"info": "B"})
        self.assertEqual(self.state["assignments"]["pending"], {})

    def test_mobile_change_marks_starter_and_finish_as_standby(self):
        self.state["tasters"] = [{"mac": "A"}, {"mac": "B"}]
        for lane in ("starter", "ziel"):
            with self.subTest(lane=lane):
                self.state["assignments"]["mapping"] = {lane: "A"}
                self.state["assignments"]["pending"] = {}
                response = self.client.post("/api/assign", json={
                    "mac": "B", "lane": lane, "only_if_free": True,
                    "expected_assignment": {"active": "A", "pending": None},
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json["pending"])
                self.assertEqual(self.state["assignments"]["mapping"], {lane: "A"})
                self.assertEqual(self.state["assignments"]["pending"], {lane: "B"})

    def test_mobile_change_rejects_invalid_expected_assignment(self):
        self.state["tasters"] = [{"mac": "A"}, {"mac": "B"}]
        before = copy.deepcopy(self.state["assignments"])
        response = self.client.post("/api/assign", json={
            "mac": "B", "lane": 1, "only_if_free": True,
            "expected_assignment": {"active": "A"},
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.state["assignments"], before)

    def test_taster_display_formats_names_given_name_first(self):
        card = self.state["startcards_per_run"]["1"][0]
        card["Name"] = "Mustermann Max"
        display = self.client.get("/api/display?mac=A").json
        self.assertEqual(display["name"], "Max Mustermann")

        card["Name"] = "Mustermann, Max Maria"
        display = self.client.get("/api/display?mac=A").json
        self.assertEqual(display["name"], "Max Maria Mustermann")

    def test_first_press_swaps_roles_when_no_run_is_running(self):
        self._assign()
        resp = self.client.post("/api/triggers", json={"mac": "B", "ts": 1})
        self.assertTrue(resp.json["swapped"])
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "B"})
        self.assertEqual(self.state["assignments"]["pending"], {})
        self.assertEqual(self.state["triggers_per_run"], {})
        self.assertEqual(self.client.get("/api/display?mac=A").json["role"], "none")
        self.assertEqual(self.client.get("/api/display?mac=B").json["role"], "lane")

    def test_press_during_running_run_keeps_standby(self):
        self.state["assignments"]["mapping"]["starter"] = "S"
        self.state["triggers_per_run"] = {"1": {"starter": {"ts": 10, "mac": "S"}}}
        self._assign()
        resp = self.client.post("/api/triggers", json={"mac": "B", "ts": 20})
        self.assertTrue(resp.json["ignored"])
        self.assertEqual(self.state["assignments"]["mapping"]["1"], "A")
        self.assertEqual(self.state["assignments"]["pending"], {"1": "B"})

    def test_immediate_flag_swaps_directly(self):
        self._assign(immediate=True)
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "B"})

    def test_cancel_pending_removes_standby(self):
        self._assign()
        resp = self.client.post("/api/cancel-pending", json={"lane": 1})
        self.assertTrue(resp.json["removed"])
        self.assertEqual(self.state["assignments"]["pending"], {})
        self.assertEqual(self.state["assignments"]["mapping"], {"1": "A"})

    def test_unassign_removes_standby(self):
        self._assign()
        self.client.post("/api/unassign", json={"lane": 1})
        self.assertEqual(self.state["assignments"]["pending"], {})

    def test_mapping_lists_pending_lane_for_taster(self):
        self.state["tasters"] = [{"mac": "A"}, {"mac": "B"}]
        self.state["startcards"]["max_lane"] = 2
        self._assign()
        data = self.client.get("/api/mapping").json
        self.assertEqual(data["unmapped_taster"][0]["pending_lane"], "1")


if __name__ == "__main__":
    unittest.main()
