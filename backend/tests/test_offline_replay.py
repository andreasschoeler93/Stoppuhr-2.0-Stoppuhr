import copy
import unittest
from unittest.mock import patch

import app as stopwatch


class OfflineReplayTests(unittest.TestCase):
    """Drücke, die nach einem Pi-Ausfall in beliebiger Reihenfolge nachgeliefert werden."""

    def setUp(self):
        self.state = stopwatch._default_state()
        stopwatch.app.config["AUTH_DISABLED"] = True
        old_secret = stopwatch.app.secret_key
        stopwatch.app.secret_key = "test-secret"
        self.addCleanup(setattr, stopwatch.app, "secret_key", old_secret)
        self.client = stopwatch.app.test_client()
        for target, kwargs in (
            ("load_state", {"side_effect": lambda: copy.deepcopy(self.state)}),
            ("save_state", {"side_effect": lambda s: self.state.update(copy.deepcopy(s))}),
            ("_write_heats_xml", {}),
            ("_stop_lockout_ms", {"return_value": 1000}),
        ):
            p = patch.object(stopwatch, target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(stopwatch.vitals_history, "add_start")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(stopwatch.longterm_vitals, "capture")
        p.start()
        self.addCleanup(p.stop)
        self.state["current_run"] = 5
        self.state["startcards_per_run"] = {
            "5": [{"Bahn": "1"}, {"Bahn": "2"}],
            "6": [{"Bahn": "1"}, {"Bahn": "2"}],
        }
        self.state["assignments"]["mapping"] = {"starter": "AA", "1": "L1", "2": "L2"}

    def press(self, mac, ts):
        return self.client.post("/api/triggers", json={"mac": mac, "ts": ts})

    def lane_time(self, run, lane):
        presses = self.state["triggers_per_run"][f"{run}"]
        return int(presses[lane]["ts"]) - int(presses["starter"]["ts"])

    def test_stop_before_start_is_kept(self):
        self.assertTrue(self.press("L1", 15_000).json["deferred"])
        self.press("AA", 10_000)
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("1"))
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 15_000)

    def test_finish_press_arriving_before_start_is_archived_without_replay(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        response = self.press("FIN", 15_000)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["deferred"])
        self.press("AA", 10_000)
        self.assertFalse((self.state.get("finish_per_run") or {}).get("5"))
        self.assertEqual(self.state["deferred_presses"][0]["lane"], stopwatch.FINISH_KEY)

    def test_finish_press_before_actual_start_is_not_recorded(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("FIN", 9_000)
        self.press("AA", 10_000)
        self.assertFalse((self.state.get("finish_per_run") or {}).get("5"))

    def test_repeated_deferred_finish_remains_passive(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("FIN", 15_000)
        self.press("FIN", 15_000)
        self.press("AA", 10_000)
        self.assertFalse((self.state.get("finish_per_run") or {}).get("5"))
        self.assertEqual(len(self.state["deferred_presses"]), 2)

    def test_old_finish_retry_does_not_create_negative_time_in_next_run(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("AA", 10_000)
        self.press("FIN", 15_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        response = self.press("FIN", 15_000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json.get("reason"), "late_finish_candidate")
        self.assertTrue(response.json["deferred"])
        self.assertFalse((self.state.get("finish_per_run") or {}).get("6"))
        self.assertEqual(self.state["finish_per_run"]["5"], [{"ts": 15_000, "mac": "FIN"}])
        self.assertFalse(self.state.get("unresolved_finish_presses"))
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 15_000)

    def test_late_finish_is_only_archived_and_not_manually_assigned(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        event = {"mac": "FIN", "ts": 19_000, "trigger_id": "boot:late"}
        response = self.client.post("/api/triggers", json=event)
        self.assertEqual(response.json["reason"], "late_finish_candidate")
        self.assertTrue(response.json["deferred"])
        retry = self.client.post("/api/triggers", json=event)
        self.assertTrue(retry.json["deferred"])
        self.assertEqual(len(self.state["deferred_presses"]), 1)
        self.assertFalse(self.state.get("unresolved_finish_presses"))
        self.assertFalse((self.state.get("finish_per_run") or {}).get("5"))

    def test_pending_late_finish_is_archived_at_competition_end(self):
        self.state["unresolved_finish_presses"] = [{"id": "p", "mac": "FIN", "ts": 19_000}]
        saved = []
        with patch.object(stopwatch, "_archive_competition", side_effect=lambda state, name: saved.append(copy.deepcopy(state)) or "archive"):
            response = self.client.post("/api/competition/end", json={"shutdown_tasters": False})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["automatic_archive"])
        self.assertEqual(saved[0]["unresolved_finish_presses"][0]["id"], "p")
        self.assertEqual(self.state["unresolved_finish_presses"], [])

    def test_deferred_press_is_archived_at_competition_end(self):
        self.press("L1", 15_000)
        saved = []
        with patch.object(stopwatch, "_archive_competition", side_effect=lambda state, name: saved.append(copy.deepcopy(state)) or "archive"):
            response = self.client.post("/api/competition/end", json={"shutdown_tasters": False})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["automatic_archive"])
        self.assertEqual(saved[0]["deferred_presses"][0]["ts"], 15_000)
        self.assertEqual(self.state["deferred_presses"], [])

    def test_deferred_press_cannot_be_promoted_from_passive_archive(self):
        event = {"mac": "L1", "ts": 15_000, "trigger_id": "event-1"}
        self.assertTrue(self.client.post("/api/triggers", json=event).json["deferred"])
        item = copy.deepcopy(self.state["deferred_presses"][0])
        response = self.client.post("/api/deferred/review", json={"index": 0})
        self.assertEqual(response.status_code, 410)
        self.assertEqual(self.state["deferred_presses"], [item])
        self.assertFalse(self.state.get("unresolved_lane_presses"))

    def test_deferred_retry_with_trigger_id_is_idempotent(self):
        event = {"mac": "L1", "ts": 15_000, "trigger_id": "event-1"}
        response = self.client.post("/api/triggers", json=event)
        self.assertTrue(response.json["deferred"])
        retry = self.client.post("/api/triggers", json=event)
        self.assertTrue(retry.json["deferred"])
        self.assertEqual(len(self.state["deferred_presses"]), 1)

    def test_deferred_press_preserves_original_role_after_reassignment(self):
        self.press("L1", 15_000)
        self.state["assignments"]["mapping"]["1"] = "L3"
        self.press("AA", 10_000)
        self.assertEqual(self.state["deferred_presses"][0]["lane"], "1")
        self.assertFalse(self.state.get("unresolved_lane_presses"))

    def test_manual_finish_resolution_validates_and_preserves_existing_indices(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("AA", 10_000)
        self.press("FIN", 18_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        self.press("FIN", 15_000)
        self.state["unresolved_finish_presses"] = [
            {"id": "legacy-late-finish", "mac": "FIN", "ts": 15_000}
        ]
        pending_id = self.state["unresolved_finish_presses"][0]["id"]
        for run_key in ("6", "999", "invalid"):
            result = self.client.post(
                "/api/finish/resolve", json={"id": pending_id, "run_key": run_key}
            )
            self.assertEqual(result.status_code, 400)
            self.assertEqual(len(self.state["unresolved_finish_presses"]), 1)
        result = self.client.post("/api/finish/resolve", json={"id": pending_id, "run_key": "5"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual([p["ts"] for p in self.state["finish_per_run"]["5"]], [18_000, 15_000])

    def test_operator_can_confirm_only_an_existing_exact_duplicate(self):
        self.state["assignments"]["mapping"][stopwatch.FINISH_KEY] = "FIN"
        self.press("AA", 10_000)
        self.press("FIN", 15_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        self.state["unresolved_finish_presses"] = [
            {
                "id": "legacy-duplicate", "mac": "FIN", "ts": 15_000,
                "trigger_id": "boot:late",
            }
        ]
        event = {"mac": "FIN", "ts": 15_000, "trigger_id": "boot:late"}
        pending = self.client.get("/api/run-status").json["unresolved_finish_presses"][0]
        self.assertTrue(pending["candidates"][0]["duplicate"])
        body = {"id": pending["id"], "run_key": "5", "action": "duplicate"}
        self.assertEqual(self.client.post("/api/finish/resolve", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/finish/resolve", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/triggers", json=event).json["run_key"], "5")
        self.assertEqual(len(self.state["finish_per_run"]["5"]), 1)

    def test_manual_assignment_preserves_pending_on_save_error(self):
        self.state["unresolved_finish_presses"] = [{"id": "p", "mac": "FIN", "ts": 15_000}]
        self.state["triggers_per_run"] = {"5": {"starter": {"ts": 10_000, "mac": "AA"}}}
        with patch.object(stopwatch, "save_state", side_effect=RuntimeError("storage unavailable")):
            result = self.client.post("/api/finish/resolve", json={"id": "p", "run_key": "5"})
        self.assertEqual(result.status_code, 500)
        self.assertEqual(len(self.state["unresolved_finish_presses"]), 1)
        self.assertFalse(self.state.get("finish_per_run"))

    def test_manual_resolution_requires_login(self):
        self.state["unresolved_finish_presses"] = [{"id": "p", "mac": "FIN", "ts": 15_000}]
        with patch.dict(stopwatch.app.config, {"AUTH_DISABLED": False}):
            with patch.object(stopwatch.auth, "load", return_value={"user": "judge"}):
                result = self.client.post("/api/finish/resolve", json={"id": "p", "run_key": "5"})
        self.assertEqual(result.status_code, 401)
        self.assertEqual(len(self.state["unresolved_finish_presses"]), 1)

    def test_start_retry_after_receipt_save_failure_does_not_stop_run(self):
        event = {"mac": "AA", "ts": 10_000, "trigger_id": "boot:start"}
        save = stopwatch.save_state
        calls = 0

        def fail_second_save(st):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("receipt save failed")
            return save(st)

        with patch.object(stopwatch, "save_state", side_effect=fail_second_save):
            first = self.client.post("/api/triggers", json=event)
        self.assertIn(first.status_code, (200, 500))
        retry = self.client.post("/api/triggers", json=event)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json["press"]["run_key"], "5")
        self.assertNotIn("5", self.state.get("stopped_by_starter", []))

    def test_starter_stop_retry_after_save_failure_does_not_start_new_run(self):
        self.press("AA", 10_000)
        event = {"mac": "AA", "ts": 20_000, "trigger_id": "boot:stop"}
        with patch.object(stopwatch, "_write_heats_xml", side_effect=RuntimeError("xml")):
            self.assertEqual(self.client.post("/api/triggers", json=event).status_code, 500)
        retry = self.client.post("/api/triggers", json=event)
        self.assertTrue(retry.json.get("stopped"))
        self.assertEqual(self.state["current_run"], 5)

    def test_automatic_advance_checks_current_completion_after_reloading(self):
        self.state["run_finished_ts"] = 9_000
        fresh = copy.deepcopy(self.state)
        fresh["run_finished_ts"] = 19_500
        with (
            patch.object(stopwatch, "now_ms", return_value=20_000),
            patch.object(stopwatch, "_auto_next_delay_ms", return_value=1_000),
            patch.object(stopwatch, "load_state", return_value=fresh),
        ):
            stopwatch._maybe_advance_run(copy.deepcopy(self.state))
        self.assertEqual(fresh["current_run"], 5)

    def test_combo_last_finish_save_is_atomic_with_run_completion(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.state["startcards_per_run"]["5"] = [{"Bahn": "1"}]
        self.press("AA", 10_000)
        event = {"mac": "AA", "ts": 20_000, "trigger_id": "boot:finish"}
        save = stopwatch.save_state
        calls = 0

        def fail_second_save(st):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("completion save failed")
            return save(st)

        with patch.object(stopwatch, "save_state", side_effect=fail_second_save):
            self.client.post("/api/triggers", json=event)
        self.assertIsNotNone(self.state.get("run_finished_ts"))
        self.assertEqual(len(self.state["finish_per_run"]["5"]), 1)
        self.assertEqual(self.client.post("/api/triggers", json=event).status_code, 200)

    def test_run_completion_uses_latest_event_time_not_latest_arrival(self):
        self.press("AA", 10_000)
        self.press("L1", 30_000)
        self.press("L2", 20_000)
        self.assertEqual(self.state["run_done_event_ts"]["5"], 30_000)

    def test_combo_completion_uses_latest_finish_event_time(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.press("AA", 10_000)
        self.press("AA", 30_000)
        self.press("AA", 20_000)
        self.assertEqual(self.state["run_done_event_ts"]["5"], 30_000)

    def test_retry_after_xml_generation_failure_finishes_processing(self):
        self.press("AA", 10_000)
        self.press("L1", 15_000)
        event = {"mac": "L2", "ts": 16_000, "trigger_id": "boot:last"}
        with patch.object(
            stopwatch, "_write_heats_xml", side_effect=[RuntimeError("xml"), None]
        ) as write:
            self.assertEqual(self.client.post("/api/triggers", json=event).status_code, 500)
            self.assertEqual(self.client.post("/api/triggers", json=event).status_code, 200)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(self.lane_time(5, "2"), 6_000)

    def test_legacy_replay_marker_does_not_block_new_presses_or_attempts(self):
        self.state["replay_pending_run"] = "missing-start"
        self.state["deferred_presses"] = [{"mac": "L2", "ts": 9_000, "lane": "2"}]
        self.assertEqual(self.press("AA", 10_000).status_code, 200)
        self.assertEqual(self.press("L1", 15_000).status_code, 200)
        self.assertEqual(self.lane_time(5, "1"), 5_000)
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("2"))
        self.assertEqual(len(self.state["deferred_presses"]), 1)
        response = self.client.post("/api/current-run", json={"run": 6})
        self.assertEqual(response.status_code, 200)

    def test_legacy_resume_endpoint_clears_marker_without_replaying(self):
        self.state["replay_pending_run"] = "missing-start"
        self.state["deferred_presses"] = [{"mac": "L1", "ts": 15_000, "lane": "1"}]
        response = self.client.post("/api/replay/resume", json={})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.state["replay_pending_run"])
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 15_000)
        self.assertFalse((self.state.get("triggers_per_run") or {}).get("5"))

    def test_late_lane_press_is_passively_archived_instead_of_reviewed(self):
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        event = {"mac": "L2", "ts": 25_000, "trigger_id": "boot:late-lane"}
        first = self.client.post("/api/triggers", json=event)
        self.assertEqual(first.json["reason"], "before_current_start")
        self.assertTrue(first.json["deferred"])
        self.assertFalse(self.state.get("unresolved_lane_presses"))
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 25_000)
        retry = self.client.post("/api/triggers", json=event)
        self.assertTrue(retry.json["deferred"])
        self.assertEqual(len(self.state["deferred_presses"]), 1)

    def test_existing_reviews_get_start_context_without_guessing_original_run(self):
        self.state["triggers_per_run"] = {
            "5": {"starter": {"ts": 10_000, "mac": "AA"}},
            "5/2": {"starter": {"ts": 10_000, "mac": "AA"}},
            "6": {"starter": {"ts": 40_000, "mac": "AA"}},
        }
        self.state["unresolved_lane_presses"] = [
            {"id": "p", "mac": "L1", "ts": 10_000, "reason": "role_changed", "original_lane": "1"}
        ]
        self.state["unresolved_finish_presses"] = [{"id": "f", "mac": "FIN", "ts": 50_000}]
        status = self.client.get("/api/run-status").json
        lane = status["unresolved_lane_presses"][0]
        self.assertNotIn("review_run_key", lane)
        self.assertEqual(
            lane["start_context"],
            {
                "before": [{"run_key": "5", "ts": 10_000}, {"run_key": "5/2", "ts": 10_000}],
                "after": [{"run_key": "6", "ts": 40_000}],
            },
        )
        self.assertEqual(
            status["unresolved_finish_presses"][0]["start_context"],
            {"before": [{"run_key": "6", "ts": 40_000}], "after": []},
        )

    def test_unassigned_deferred_press_remains_passively_archived(self):
        self.press("L1", 15_000)
        self.state["assignments"]["mapping"].pop("1")
        response = self.press("AA", 10_000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            (self.state["deferred_presses"][0]["mac"], self.state["deferred_presses"][0]["ts"]),
            ("L1", 15_000),
        )
        self.assertFalse(self.state.get("unresolved_lane_presses"))

    def test_moved_lane_press_keeps_original_lane_after_role_change(self):
        self.state["assignments"]["mapping"] = {"starter": "AA", "1": "L2", "2": "L1"}
        self.state["triggers_per_run"] = {
            "5": {"starter": {"ts": 10_000, "mac": "AA"}, "1": {"ts": 30_000, "mac": "L1"}}
        }
        self.assertEqual(self.press("AA", 20_000).status_code, 200)
        self.assertEqual(self.state["deferred_presses"][0]["lane"], "1")
        self.assertEqual(self.press("AA", 25_000).status_code, 200)
        self.assertEqual((self.state["deferred_presses"][0]["lane"], self.state["deferred_presses"][0]["mac"]), ("1", "L1"))
        self.assertFalse(self.state.get("unresolved_lane_presses"))
        self.assertFalse((self.state["triggers_per_run"]["6"]).get("2"))

    def test_operator_resolves_lane_review_without_overwriting_existing_results(self):
        self.state["triggers_per_run"] = {
            "5": {"starter": {"ts": 10_000, "mac": "AA"}, "1": {"ts": 17_000, "mac": "L1"}}
        }
        self.state["unresolved_lane_presses"] = [
            {
                "id": "p",
                "mac": "L2",
                "ts": 18_000,
                "trigger_id": "boot:late",
                "reason": "role_changed",
            },
        ]
        base = {"id": "p", "action": "assign", "run_key": "5", "lane": "1", "note": "Protokoll"}
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=base).status_code, 400)
        body = {**base, "lane": "2"}
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=body).status_code, 200)
        self.assertEqual(self.lane_time(5, "1"), 7_000)
        self.assertEqual(self.lane_time(5, "2"), 8_000)
        self.assertIsNotNone(self.state["run_finished_ts"])
        self.assertEqual(self.state["reviewed_lane_presses"][0]["note"], "Protokoll")
        retry = self.client.post(
            "/api/triggers", json={"mac": "L2", "ts": 18_000, "trigger_id": "boot:late"}
        )
        self.assertEqual(retry.status_code, 200)

    def test_operator_can_park_review_without_erasing_raw_event(self):
        self.state["unresolved_lane_presses"] = [
            {"id": "p", "mac": "L2", "ts": 18_000, "reason": "role_changed"}
        ]
        body = {
            "id": "p",
            "action": "park",
            "run_key": None,
            "lane": None,
            "note": "Fehlausloesung",
        }
        response = self.client.post("/api/lane-review/resolve", json={**body, "note": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["reviewed_lane_presses"][0]["note"], "")
        self.state["unresolved_lane_presses"] = [
            {"id": "p2", "mac": "L2", "ts": 18_001, "reason": "role_changed"}
        ]
        body["id"] = "p2"
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=body).status_code, 200)
        self.assertEqual(self.state["reviewed_lane_presses"][1]["note"], "Fehlausloesung")
        self.assertEqual(self.state["unresolved_lane_presses"], [])

    def test_operator_can_park_finish_with_reason_and_archive_raw_data(self):
        self.state["unresolved_finish_presses"] = [
            {"id": "p", "mac": "FIN", "ts": 15_000, "trigger_id": "boot:finish"}
        ]
        body = {"id": "p", "action": "park", "run_key": None, "note": "Fehlausloesung"}
        response = self.client.post("/api/finish/resolve", json={**body, "note": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state["finish_resolution_receipts"]["p"]["note"], "")
        self.state["unresolved_finish_presses"] = [
            {"id": "p2", "mac": "FIN", "ts": 15_001, "trigger_id": "boot:finish-2"}
        ]
        body["id"] = "p2"
        self.assertEqual(self.client.post("/api/finish/resolve", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/finish/resolve", json=body).status_code, 200)
        self.assertEqual(self.state["finish_resolution_receipts"]["p2"]["note"], "Fehlausloesung")
        retry = self.client.post(
            "/api/triggers", json={"mac": "FIN", "ts": 15_000, "trigger_id": "boot:finish"}
        )
        self.assertEqual(retry.status_code, 200)
        self.assertFalse(self.state.get("finish_per_run"))

    def test_parked_lane_can_be_reopened_and_assigned_without_losing_history(self):
        self.state["triggers_per_run"] = {"5": {"starter": {"ts": 10_000, "mac": "AA"}}}
        event = {"id": "p", "mac": "L2", "ts": 18_000, "trigger_id": "boot:lane",
                 "reason": "role_changed", "original_lane": "2"}
        self.state["unresolved_lane_presses"] = [event]
        park = {"id": "p", "action": "park", "run_key": None, "lane": None}
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=park).status_code, 200)
        status = self.client.get("/api/run-status").json
        self.assertFalse(status["unresolved_lane_presses"])
        parked = status["parked_lane_presses"][0]
        reopen = {"kind": "lane", "id": "p", "park_token": parked["park_token"]}
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        restored = self.state["unresolved_lane_presses"][0]
        self.assertEqual(restored["trigger_id"], event["trigger_id"])
        self.assertEqual(restored["review_history"][0]["note"], "")
        self.assertEqual(self.client.post("/api/triggers", json={
            "mac": event["mac"], "ts": event["ts"], "trigger_id": event["trigger_id"],
        }).json["id"], "p")
        assign = {"id": "p", "action": "assign", "run_key": "5", "lane": "2", "note": "Geprüft"}
        response = self.client.post("/api/lane-review/resolve", json={**assign, "note": ""})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=assign).status_code, 200)
        history = self.state["reviewed_lane_presses"][0]["review_history"]
        self.assertEqual(history[0]["action"], "park")
        self.assertEqual(self.lane_time(5, "2"), 8_000)
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 409)

    def test_parked_finish_can_be_reopened_and_assigned(self):
        self.state["triggers_per_run"] = {"5": {"starter": {"ts": 10_000, "mac": "AA"}}}
        self.state["unresolved_finish_presses"] = [
            {"id": "p", "mac": "FIN", "ts": 15_000, "trigger_id": "boot:finish"}
        ]
        park = {"id": "p", "action": "park", "run_key": None, "note": "Später prüfen"}
        self.assertEqual(self.client.post("/api/finish/resolve", json=park).status_code, 200)
        parked = self.client.get("/api/run-status").json["parked_finish_presses"][0]
        reopen = {"kind": "finish", "id": "p", "park_token": parked["park_token"]}
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        self.assertEqual(self.client.post("/api/finish/resolve", json={
            "id": "p", "action": "assign", "run_key": "5",
        }).status_code, 200)
        self.assertEqual(self.state["finish_per_run"]["5"][0]["ts"], 15_000)
        self.assertEqual(self.state["finish_resolution_receipts"]["p"]["review_history"][0]["note"],
                         "Später prüfen")

    def test_reopening_legacy_finish_preserves_data_if_save_fails(self):
        self.state["finish_resolution_receipts"] = {
            "p": {"action": "park", "run_key": None, "index": None,
                  "mac": "FIN", "ts": 15_000, "trigger_id": "boot:finish", "note": "alt"}
        }
        reopen = {"kind": "finish", "id": "p", "park_token": None}
        with patch.object(stopwatch, "save_state", side_effect=RuntimeError("storage unavailable")):
            response = self.client.post("/api/press-review/reopen", json=reopen)
            self.assertEqual(response.status_code, 500)
        self.assertIn("p", self.state["finish_resolution_receipts"])
        self.assertFalse(self.state.get("unresolved_finish_presses"))
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        restored = self.state["unresolved_finish_presses"][0]
        self.assertEqual(restored["trigger_id"], "boot:finish")
        self.assertEqual(restored["review_history"][0]["note"], "alt")

    def test_reopening_legacy_parked_press_is_safe_and_capacity_checked(self):
        self.state["reviewed_lane_presses"] = [
            {"id": "p", "mac": "L2", "ts": 18_000, "reason": "role_changed",
             "action": "park", "run_key": None, "lane": None, "note": "alt", "reviewed_ts": 20_000}
        ]
        self.state["unresolved_lane_presses"] = [
            {"id": str(i)} for i in range(stopwatch.PRESS_REVIEW_MAX_COUNT)
        ]
        reopen = {"kind": "lane", "id": "p", "park_token": None}
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 409)
        self.assertEqual(len(self.state["reviewed_lane_presses"]), 1)
        self.state["unresolved_lane_presses"] = []
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 200)
        history = self.state["unresolved_lane_presses"][0]["review_history"]
        self.assertEqual(history[0]["note"], "alt")
        self.assertEqual(self.client.post("/api/lane-review/resolve", json={
            "id": "p", "action": "park", "run_key": None, "lane": None, "note": "",
        }).status_code, 200)
        self.assertEqual(self.client.post("/api/press-review/reopen", json=reopen).status_code, 409)

    def test_operator_can_recover_finish_press_and_complete_combo_run(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.state["startcards_per_run"]["5"] = [{"Bahn": "1"}]
        self.state["triggers_per_run"] = {"5": {"starter": {"ts": 10_000, "mac": "AA"}}}
        self.state["unresolved_lane_presses"] = [
            {"id": "p", "mac": "FIN", "ts": 18_000, "reason": "role_changed"},
        ]
        body = {
            "id": "p",
            "action": "finish",
            "run_key": "5",
            "lane": None,
            "note": "Zielprotokoll",
        }
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/lane-review/resolve", json=body).status_code, 200)
        self.assertEqual(self.state["finish_per_run"]["5"][0]["ts"], 18_000)
        self.assertIsNotNone(self.state["run_finished_ts"])

    def test_manual_lane_review_requires_login_and_preserves_pending_on_save_error(self):
        self.state["unresolved_lane_presses"] = [
            {"id": "p", "mac": "L2", "ts": 18_000, "reason": "role_changed"}
        ]
        body = {"id": "p", "action": "park", "run_key": None, "lane": None, "note": "Protokoll"}
        with patch.dict(stopwatch.app.config, {"AUTH_DISABLED": False}):
            with patch.object(stopwatch.auth, "load", return_value={"user": "judge"}):
                self.assertEqual(
                    self.client.post("/api/lane-review/resolve", json=body).status_code, 401
                )
        with patch.object(stopwatch, "save_state", side_effect=RuntimeError("storage unavailable")):
            self.assertEqual(
                self.client.post("/api/lane-review/resolve", json=body).status_code, 500
            )
        self.assertEqual(len(self.state["unresolved_lane_presses"]), 1)
        self.assertFalse(self.state.get("reviewed_lane_presses"))

    def test_rejected_trigger_logs_reason_and_identity(self):
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        with self.assertLogs(stopwatch.logger, level="WARNING") as logs:
            response = self.client.post(
                "/api/triggers",
                json={
                    "mac": "L1",
                    "ts": 20_000,
                    "trigger_id": "boot:press",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(
            any("Double press detected." in line and "boot:press" in line for line in logs.output)
        )

    def test_lane_retry_with_trigger_id_is_idempotent_after_run_change(self):
        self.press("AA", 10_000)
        event = {"mac": "L1", "ts": 20_000, "trigger_id": "boot:lane-1"}
        first = self.client.post("/api/triggers", json=event)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        repeated = self.client.post("/api/triggers", json=event)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json["press"]["run_key"], "5")
        self.assertEqual(repeated.json["press"]["lane"], "1")
        self.assertFalse((self.state["triggers_per_run"].get("6") or {}).get("1"))

    def test_lane_retry_before_run_end_is_idempotent(self):
        self.press("AA", 10_000)
        event = {"mac": "L1", "ts": 20_000, "trigger_id": "boot:lane-1"}
        first = self.client.post("/api/triggers", json=event)
        retry = self.client.post("/api/triggers", json=event)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json["press"], first.json["press"])

    def test_deferred_lane_retry_remains_passive_after_start(self):
        event = {"mac": "L1", "ts": 15_000, "trigger_id": "boot:lane-1"}
        self.assertTrue(self.client.post("/api/triggers", json=event).json["deferred"])
        self.press("AA", 10_000)
        retry = self.client.post("/api/triggers", json=event)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json["deferred"])
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("1"))
        self.assertEqual(len(self.state["deferred_presses"]), 1)

    def test_same_trigger_id_with_different_timestamp_is_rejected(self):
        self.press("AA", 10_000)
        event = {"mac": "L1", "ts": 20_000, "trigger_id": "boot:lane-1"}
        self.client.post("/api/triggers", json=event)
        event["ts"] = 25_000
        retry = self.client.post("/api/triggers", json=event)
        self.assertEqual(retry.status_code, 422)
        self.assertEqual(self.lane_time(5, "1"), 10_000)

    def test_ignored_lockout_press_retry_stays_ignored_after_run_change(self):
        self.press("AA", 10_000)
        event = {"mac": "L1", "ts": 10_500, "trigger_id": "boot:lockout"}
        first = self.client.post("/api/triggers", json=event)
        self.assertEqual(first.json["reason"], "stop_lockout")
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.press("AA", 40_000)
        retry = self.client.post("/api/triggers", json=event)
        self.assertEqual(retry.json["reason"], "stop_lockout")
        self.assertFalse(self.state.get("unresolved_lane_presses"))
        conflict = self.client.post("/api/triggers", json={**event, "ts": 10_501})
        self.assertEqual(conflict.status_code, 422)

    def test_deferred_buffer_size_never_rejects_new_presses(self):
        self.assertEqual(self.press("L1", 15_000).status_code, 200)
        self.assertEqual(self.press("L2", 16_000).status_code, 200)
        accepted = self.press("L1", 17_000)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(
            {(p["mac"], p["ts"]) for p in self.state["deferred_presses"]},
            {("L1", 15_000), ("L2", 16_000), ("L1", 17_000)},
        )

    def test_old_deferred_press_is_not_expired_by_new_press(self):
        with patch.object(stopwatch, "now_ms", return_value=1_000):
            self.press("L1", 15_000)
        with patch.object(stopwatch, "now_ms", return_value=2_000_000):
            self.press("L2", 16_000)
        self.assertEqual(len(self.state["deferred_presses"]), 2)

    def test_start_does_not_replay_passively_stored_presses(self):
        self.press("L1", 15_000)
        self.press("L2", 16_000)
        response = self.press("AA", 10_000)
        self.assertEqual(response.status_code, 200)
        self.assertFalse((self.state.get("triggers_per_run") or {})["5"].get("1"))
        self.assertFalse((self.state.get("triggers_per_run") or {})["5"].get("2"))
        self.assertEqual(len(self.state["deferred_presses"]), 2)

    def test_combo_starter_retry_does_not_replay_or_stop_again(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.press("L1", 15_000)
        self.assertEqual(self.press("AA", 10_000).status_code, 200)
        retry = self.press("AA", 10_000)
        self.assertEqual(retry.status_code, 200)
        self.assertFalse((self.state.get("triggers_per_run") or {})["5"].get("1"))
        self.assertEqual(len(self.state["deferred_presses"]), 1)
        self.assertFalse((self.state.get("finish_per_run") or {}).get("5"))

    def test_stops_of_two_runs_arrive_before_second_start(self):
        # Reihenfolge der Ankunft: Start 1, alle Stopps beider Läufe, erst dann Start 2
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("L2", 21_000)
        self.assertEqual(self.press("L1", 50_000).json["reason"], "next_run_not_started")
        self.assertEqual(self.press("L2", 53_000).json["reason"], "next_run_not_started")
        self.press("AA", 40_000)
        self.assertEqual(self.state["current_run"], 6)
        self.assertEqual(self.lane_time(5, "1"), 10_000)
        self.assertEqual(self.lane_time(5, "2"), 11_000)
        self.assertIsNone((self.state["triggers_per_run"].get("6") or {}).get("1"))
        self.assertIsNone((self.state["triggers_per_run"].get("6") or {}).get("2"))
        self.assertEqual([p["ts"] for p in self.state["deferred_presses"]], [50_000, 53_000])

    def test_stop_after_starter_stop_belongs_to_next_run(self):
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("AA", 25_000)  # Starter beendet den Lauf, Bahn 2 bleibt leer
        self.assertEqual(self.press("L2", 50_000).json["reason"], "next_run_not_started")
        self.press("AA", 40_000)
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("2"))
        self.assertIsNone((self.state["triggers_per_run"].get("6") or {}).get("2"))
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 50_000)

    def test_late_stop_before_starter_stop_stays_in_run(self):
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("AA", 25_000)
        self.press("L2", 24_000)
        self.assertEqual(self.lane_time(5, "2"), 14_000)

    def test_next_run_stop_arriving_before_starter_stop_moves_to_next_run(self):
        self.press("AA", 10_000)
        self.press("L1", 20_000)
        self.press("L2", 50_000)  # eigentlich Lauf 6, kam vor dem Starter-Stopp an
        self.press("AA", 25_000)
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("2"))
        self.press("AA", 40_000)
        self.assertIsNone((self.state["triggers_per_run"].get("6") or {}).get("2"))
        self.assertEqual(self.state["deferred_presses"][0]["ts"], 50_000)

    def test_lanes_without_taster_do_not_block_next_run(self):
        # Fuenf Bahnen im Lauf, aber nur Bahn 2 hat einen Taster
        self.state["startcards_per_run"]["5"] = [{"Bahn": str(i)} for i in range(1, 6)]
        self.state["assignments"]["mapping"] = {"starter": "AA", "2": "L2"}
        self.press("AA", 10_000)
        self.press("L2", 20_000)
        self.assertIsNotNone(self.state["run_finished_ts"])
        self.press("AA", 60_000)
        self.assertEqual(self.state["current_run"], 6)

    def test_combo_starter_starts_next_run_after_grace(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.state["assignments"]["mapping"] = {"starter": "AA", "2": "L2"}
        self.press("AA", 10_000)
        self.press("L2", 20_000)  # einzige Bahn mit Taster: Lauf beendet
        self.press("AA", 60_000)  # neuer Start, kein Zieleinlauf
        self.assertEqual(self.state["current_run"], 6)

    def test_combo_finish_count_ends_run(self):
        self.state["settings"]["starter_is_finish"] = "1"
        self.press("AA", 10_000)
        self.press("AA", 20_000)
        self.press("AA", 21_000)
        self.assertIsNotNone(self.state["run_finished_ts"])
        self.press("AA", 60_000)
        self.assertEqual(self.state["current_run"], 6)

    def test_unrelated_old_press_is_not_counted(self):
        self.press("L1", 1_000)
        self.press("AA", 10_000)
        self.assertIsNone(self.state["triggers_per_run"]["5"].get("1"))


if __name__ == "__main__":
    unittest.main()
