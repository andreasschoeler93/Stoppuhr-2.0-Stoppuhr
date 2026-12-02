import copy
import unittest
from unittest.mock import patch

import app as stopwatch


class SdBackupApiTests(unittest.TestCase):
    def setUp(self):
        self.state = stopwatch._default_state()
        stopwatch.app.config["AUTH_DISABLED"] = True
        self.client = stopwatch.app.test_client()
        state_patch = patch.object(
            stopwatch, "load_state", side_effect=lambda: copy.deepcopy(self.state)
        )
        state_patch.start()
        self.addCleanup(state_patch.stop)

    def test_local_status_uses_root_service_proxy(self):
        result = {"job": {"state": "idle"}, "source": {"device": "/dev/mmcblk0"}, "targets": []}
        with patch.object(stopwatch, "_local_sd_backup_call", return_value=(result, 200)) as call:
            response = self.client.get("/api/sd-backup/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, result)
        call.assert_called_once_with("/sd-backup/status")

    def test_peer_status_uses_trusted_partner_service(self):
        result = {"job": {"state": "idle"}, "source": {"device": "/dev/sda"}, "targets": []}
        with patch.object(stopwatch.node_info, "peer_call", return_value=result) as call:
            response = self.client.get("/api/sd-backup/status?target=peer")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, result)
        call.assert_called_once_with("/sd-backup/status", timeout=10)

    def test_start_is_blocked_during_a_run(self):
        self.state["current_run"] = 1
        self.state["triggers_per_run"] = {"1": {"starter": {"ts": 1}}}
        with patch.object(stopwatch, "_local_sd_backup_call") as call:
            response = self.client.post(
                "/api/sd-backup/start",
                json={"target_id": "id", "confirmation": "id"},
            )

        self.assertEqual(response.status_code, 409)
        call.assert_not_called()

    def test_peer_start_is_forwarded_to_the_partner_service(self):
        result = {"job": {"state": "running"}}
        with patch.object(stopwatch.node_info, "peer_call", return_value=result) as call:
            response = self.client.post(
                "/api/sd-backup/start?target=peer",
                json={"target_id": "id", "confirmation": "id"},
            )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json, result)
        call.assert_called_once_with(
            "/sd-backup/start",
            {"target_id": "id", "confirmation": "id"},
            timeout=10,
        )

    def test_start_rejects_non_object_json(self):
        response = self.client.post("/api/sd-backup/start", json=[])
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
