import os
import tempfile
import unittest
from unittest.mock import patch

import sd_backup


GIB = 1024 ** 3


def _disk(name, size, tran=None, read_only="0", model="Disk", serial=None, children=None):
    return {
        "name": name,
        "path": f"/dev/{name}",
        "type": "disk",
        "size": size,
        "ro": read_only,
        "tran": tran,
        "model": model,
        "serial": serial or name,
        "children": children or [],
    }


class SdBackupTests(unittest.TestCase):
    def setUp(self):
        sd_backup.end_update()
        with sd_backup._JOB_LOCK:
            sd_backup._JOB.clear()
            sd_backup._JOB.update({
                "state": "idle",
                "bytes_copied": 0,
                "total_bytes": 0,
                "progress_percent": 0,
                "error": None,
            })

    def tearDown(self):
        sd_backup.end_update()

    def test_device_discovery_excludes_system_disk_and_rejects_small_or_read_only_targets(self):
        root = _disk(
            "mmcblk0", 32 * GIB, model="System card",
            children=[{
                "name": "mmcblk0p2",
                "path": "/dev/mmcblk0p2",
                "type": "part",
                "size": 30 * GIB,
                "pkname": "mmcblk0",
            }],
        )
        large_usb = _disk("sda", 64 * GIB, tran="usb", model="Backup card")
        small_usb = _disk("sdb", 16 * GIB, tran="usb")
        read_only_usb = _disk("sdc", 64 * GIB, tran="usb", read_only="1")
        sata = _disk("sdd", 64 * GIB, tran="sata")

        with (
            patch.object(
                sd_backup, "_run_lsblk_tree",
                return_value=[root, large_usb, small_usb, read_only_usb, sata],
            ),
            patch.object(sd_backup, "_run", return_value="/dev/mmcblk0p2"),
        ):
            inventory = sd_backup.discover_devices()

        self.assertEqual(inventory["source"]["device"], "/dev/mmcblk0")
        targets = {target["device"]: target for target in inventory["targets"]}
        self.assertEqual(set(targets), {"/dev/sda", "/dev/sdb", "/dev/sdc"})
        self.assertTrue(targets["/dev/sda"]["eligible"])
        self.assertFalse(targets["/dev/sdb"]["eligible"])
        self.assertFalse(targets["/dev/sdc"]["eligible"])

    def test_update_reservation_prevents_a_backup_before_device_discovery(self):
        self.assertTrue(sd_backup.begin_update())
        with patch.object(sd_backup, "discover_devices") as discover:
            with self.assertRaises(sd_backup.BackupBusyError):
                sd_backup.start("target-id", "target-id")
        discover.assert_not_called()

    def test_begin_update_refuses_to_reserve_while_backup_is_running(self):
        sd_backup._set_job(state="running")
        self.assertFalse(sd_backup.begin_update())

    def test_copy_overwrites_entire_larger_target_and_zeroes_unused_tail(self):
        source_data = bytes(range(64))
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = os.path.join(temp_dir, "source.bin")
            target_path = os.path.join(temp_dir, "target.bin")
            with open(source_path, "wb") as source:
                source.write(source_data)
            with open(target_path, "wb") as target:
                target.write(b"X" * 128)

            with patch.object(sd_backup.os, "sync", create=True):
                sd_backup._copy_disk(source_path, target_path, len(source_data), 128)

            with open(target_path, "rb") as target:
                result = target.read()

        self.assertEqual(result[:len(source_data)], source_data)
        self.assertEqual(result[len(source_data):], bytes(128 - len(source_data)))


if __name__ == "__main__":
    unittest.main()
