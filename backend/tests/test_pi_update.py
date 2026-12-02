import copy
import unittest
from unittest.mock import patch

import app as stopwatch
import pi_update


class PiUpdateTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.client = stopwatch.app.test_client()
        patches = [
            patch.object(stopwatch, "load_state", side_effect=lambda: copy.deepcopy(self.state)),
            patch.object(pi_update, "available", return_value=True),
            patch.object(pi_update, "switch_to", return_value="abc1234"),
            patch.object(stopwatch.threading, "Timer"),
            patch.object(
                stopwatch, "_local_sd_backup_call",
                return_value=({"job": {"state": "idle"}}, 200),
            ),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    def _deploy(self, **extra):
        return self.client.post("/api/pi-update/deploy", json={"tag": "v0.7.0", **extra})

    def test_deploy_switches_and_schedules_restart(self):
        resp = self._deploy()
        self.assertTrue(resp.json["ok"])
        self.mocks[2].assert_called_once_with("v0.7.0")
        self.mocks[3].return_value.start.assert_called_once()

    def test_invalid_tag_is_rejected(self):
        resp = self.client.post("/api/pi-update/deploy", json={"tag": "main; rm -rf /"})
        self.assertEqual(resp.status_code, 400)
        self.mocks[2].assert_not_called()

    def test_blocked_while_run_is_running(self):
        self.state["triggers_per_run"] = {"1": {"starter": {"ts": 1}}}
        self.state["current_run"] = 1
        self.assertEqual(self._deploy(confirm="UPDATE").status_code, 409)
        self.mocks[2].assert_not_called()

    def test_deploy_is_blocked_while_sd_backup_is_running(self):
        self.mocks[4].return_value = ({"job": {"state": "running"}}, 200)
        resp = self._deploy()
        self.assertEqual(resp.status_code, 409)
        self.assertIn("SD-Karten-Backup", resp.json["error"])
        self.mocks[2].assert_not_called()

    def test_deploy_is_blocked_while_another_pi_update_is_reserved(self):
        self.mocks[4].return_value = ({"job": {"state": "idle"}, "update_in_progress": True}, 200)
        resp = self._deploy()
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Pi-Update läuft bereits", resp.json["error"])
        self.mocks[2].assert_not_called()

    def test_locked_after_competition_start_without_confirmation(self):
        self.state["triggers_per_run"] = {"1": {"starter": {"ts": 1}}}
        self.state["run_finished_ts"] = 5
        self.assertEqual(self._deploy().status_code, 409)
        self.assertEqual(self._deploy(confirm="UPDATE").status_code, 200)

    def test_failed_switch_returns_error_and_no_restart(self):
        self.mocks[2].side_effect = RuntimeError("dirty")
        resp = self._deploy()
        self.assertEqual(resp.status_code, 500)
        self.mocks[3].return_value.start.assert_not_called()

    def test_peer_deploy_goes_through_partner_service(self):
        with patch.object(stopwatch.node_info, "peer_call", return_value={"ok": True, "commit": "def5678"}) as call:
            resp = self._deploy(target="peer")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json["peer"])
        call.assert_called_once()
        self.assertEqual(call.call_args.args[:2], ("/pi-update", {"tag": "v0.7.0"}))
        self.mocks[2].assert_not_called()
        self.mocks[3].return_value.start.assert_not_called()

    def test_peer_deploy_reports_unreachable_partner(self):
        with patch.object(stopwatch.node_info, "peer_call", side_effect=RuntimeError("Partner-Pi nicht erreichbar")):
            resp = self._deploy(target="peer")
        self.assertEqual(resp.status_code, 500)

    def test_tag_parser(self):
        self.assertEqual(pi_update.parse_tag("v0.7.1"), (0, 7, 1))
        self.assertIsNone(pi_update.parse_tag("v0.7.1-pi"))
        self.assertIsNone(pi_update.parse_tag("--upload-pack=x"))


if __name__ == "__main__":
    unittest.main()
