"""Regression tests for the approved stable AVD identity plan."""
import hashlib
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from device_library.adapter import (
    AndroidAdapter,
    ObservationError,
    StartOutcomeError,
    _volume_uuid,
    avd_identity,
)
from device_library.core import Fault, Library


class AVDVolumeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.avd = self.root / "Test.avd"
        self.avd.mkdir()
        (self.avd / "config.ini").write_text("AvdId=Test\n")
        (self.root / "Test.ini").write_text(f"path={self.avd}\n")
        self.alias = self.root / "Alias.avd"
        self.alias.symlink_to(self.avd, target_is_directory=True)
        self.running = False
        self.launch_id = None
        self.calls = []
        self.adapter = AndroidAdapter(runner=self.run_command)
        self.lib = Library(self.root / "ledger", self.adapter, initialize=True)
        with patch.object(Path, "stat", self.stat_with_device(self.avd, 16777234)):
            self.device = self.lib.register("emulator", "Test", {
                "avd_name": "Test", "avd_path": str(self.alias),
                "avd_identity": avd_identity(self.alias), "sdk_root": "/sdk"})
        self.other = self.lib.register("physical", "Unrelated", {
            "hardware_serial": "hardware-1", "model": "Pixel 7",
            "serials": ["physical-1"]})
        self.token = "test-token-" * 8

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    @staticmethod
    def stat_with_device(path, device):
        original = Path.stat

        def stat(target, *args, **kwargs):
            result = original(target, *args, **kwargs)
            if target == path:
                return SimpleNamespace(st_dev=device, st_ino=result.st_ino,
                                       st_mode=result.st_mode)
            return result

        return stat

    @staticmethod
    def diskutil_volume_uuid(mount_point):
        info = subprocess.run(["/usr/sbin/diskutil", "info", "-plist",
                               str(mount_point)], check=True, capture_output=True)
        return plistlib.loads(info.stdout)["VolumeUUID"].lower()

    def run_command(self, args):
        self.calls.append(list(args))
        if args[0] == "/usr/bin/env":
            self.running = True
            self.launch_id = next((item.split("=", 1)[1] for item in args
                                   if item.startswith("DEVICE_LIBRARY_LAUNCH_ID=")), None)
            return "Emulator started successfully\n"
        if args == ["adb", "devices", "-l"]:
            row = "emulator-5554 device transport_id:1\n" if self.running else ""
            return "List of devices attached\n" + row
        if args == ["adb", "-s", "emulator-5554", "emu", "avd", "name"]:
            return "Test\nOK\n"
        if args == ["ps", "-axo", "pid=,comm="]:
            return "123 /sdk/emulator/emulator" if self.running else ""
        if args == ["ps", "eww", "-p", "123", "-o", "command="]:
            token = f" DEVICE_LIBRARY_LAUNCH_ID={self.launch_id}" if self.launch_id else ""
            return (f"/sdk/emulator/emulator -avd Test -port 5554 "
                    f"ANDROID_AVD_HOME={self.root}{token}")
        if args[:2] == ["lsof", "-nP"]:
            return ("COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
                    "emulator 123 user 10u IPv4 0x1 0t0 TCP 127.0.0.1:5554 (LISTEN)\n")
        if args[:2] == ["android", "layout"]:
            output = Path(args[args.index("--output") + 1])
            output.write_text('{"elements":[]}')
            return ""
        if args == ["adb", "-s", "emulator-5554", "shell", "getprop", "sys.boot_completed"]:
            return "1\n"
        if args == ["adb", "-s", "emulator-5554", "shell", "dumpsys", "window", "windows"]:
            return "mCurrentFocus=Launcher\n"
        self.fail(f"unexpected device command: {args}")

    def assert_only_avd_is_quarantined(self, result):
        avd_id, other_id = self.device["id"], self.other["id"]
        self.assertTrue(result["complete"], result)
        self.assertTrue(result["capacity_trusted"], result)
        self.assertEqual(set(result["isolated_devices"]), {avd_id})
        self.assertEqual(self.lib.device(avd_id)["state"], "quarantined")
        self.assertNotEqual(self.lib.device(other_id)["state"], "quarantined")
        self.assertEqual(set(result["_observation"]["device_errors"]), {avd_id})

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_device_number_change_still_cold_starts_and_emits_registered_identity(self):
        """The approved plan requires the 16777234 to 16777233 change to remain borrowable."""
        with patch.object(Path, "stat", self.stat_with_device(self.avd, 16777233)):
            request = self.lib.borrow("worker", "session", "device-number-change",
                                      {"kind": "emulator"}, self.token)
            self.lib.tick()
        current = self.lib.request(request["id"])
        registered = self.lib.device(self.device["id"])
        identity = self.device["spec"]["avd_identity"]
        self.assertTrue(identity.startswith("v2:"))
        self.assertEqual(current["state"], "active")
        self.assertEqual(current["lease"]["state"], "active")
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertEqual(current["selector"]["serial"], "emulator-5554")
        self.assertEqual(registered["observation"]["identity"], identity)
        observed = [event for event in self.lib.history(device=self.device["id"])
                    if event["type"] == "identity_observed"]
        self.assertEqual(observed[-1]["payload"]["identity"], identity)
        self.assertFalse(any(event["type"] == "device_observation_untrusted"
                             for event in self.lib.history(device=self.device["id"])))

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_v2_identity_uses_volume_uuid_directory_inode_and_config_digest(self):
        """The approved plan specifies the volume UUID, directory inode, and config digest as v2 fields."""
        identity = self.device["spec"]["avd_identity"]
        volume_uuid, inode, config_digest = identity.removeprefix("v2:").split(":")
        st = os.stat(self.avd)
        expected_digest = hashlib.sha256((self.avd / "config.ini").read_bytes()).hexdigest()
        data_uuid = self.diskutil_volume_uuid("/System/Volumes/Data")
        self.assertEqual(volume_uuid, data_uuid)
        self.assertEqual(int(inode), st.st_ino)
        self.assertEqual(config_digest, expected_digest)
        self.assertEqual(self.device["spec"]["avd_path"], str(self.avd.resolve()))

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_identity_change_revokes_lease_without_releasing_occupancy(self):
        """The approved plan keeps existing lease fencing and occupancy on identity failure."""
        with patch.object(Path, "stat", self.stat_with_device(self.avd, 16777233)):
            request = self.lib.borrow("worker", "session", "identity-change",
                                      {"kind": "emulator"}, self.token)
            self.lib.tick()
        lease_id = self.lib.request(request["id"])["lease"]["id"]
        (self.avd / "config.ini").write_text("AvdId=Changed\n")
        result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)
        self.assertEqual(self.lib.lease(lease_id)["state"], "revoked")
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertNotEqual(self.lib.device(self.other["id"])["state"], "quarantined")

    @unittest.skipUnless(sys.platform == "darwin", "macOS volume UUID comparison")
    def test_measured_different_volume_uuid_isolates_only_target(self):
        """The approved plan requires a different measured volume UUID to isolate one AVD."""
        other_volume = Path("/System/Volumes/Preboot")
        if not other_volume.is_dir():
            self.skipTest("No second mounted macOS volume is available")
        changed_uuid = _volume_uuid(other_volume)
        self.assertEqual(changed_uuid, self.diskutil_volume_uuid(other_volume))
        if changed_uuid == self.diskutil_volume_uuid("/System/Volumes/Data"):
            self.skipTest("No distinct mounted volume UUID is available")
        with patch("device_library.adapter._volume_uuid", return_value=changed_uuid):
            result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_replaced_directory_inode_isolates_only_target(self):
        """The approved plan requires directory replacement to fail identity validation."""
        original_inode = os.stat(self.avd).st_ino
        moved = self.root / "Test.old.avd"
        replacement = self.root / "Replacement.avd"
        self.avd.rename(moved)
        replacement.mkdir()
        (replacement / "config.ini").write_text("AvdId=Test\n")
        replacement.rename(self.avd)
        self.assertNotEqual(os.stat(self.avd).st_ino, original_inode)
        result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)
        self.assertIn("storage identity changed", result["_observation"]["device_errors"][self.device["id"]])

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_changed_config_digest_isolates_only_target(self):
        """The approved plan requires changed config.ini bytes to fail identity validation."""
        (self.avd / "config.ini").write_text("AvdId=Changed\n")
        with self.assertRaises(StartOutcomeError) as error:
            self.adapter.start(self.device)
        self.assertFalse(error.exception.launch_executed)
        self.assertFalse(any(args[0] == "/usr/bin/env" for args in self.calls))
        result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_changed_launch_descriptor_path_isolates_only_target(self):
        """The approved plan retains the launch descriptor path check in shared validation."""
        other_path = self.root / "Other.avd"
        other_path.mkdir()
        (other_path / "config.ini").write_text("AvdId=Other\n")
        (self.root / "Test.ini").write_text(f"path={other_path}\n")
        with self.assertRaises(StartOutcomeError) as error:
            self.adapter.start(self.device)
        self.assertFalse(error.exception.launch_executed)
        self.assertFalse(any(args[0] == "/usr/bin/env" for args in self.calls))
        result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_unverifiable_volume_identity_blocks_start_and_isolates(self):
        """The approved plan requires unverifiable v2 storage to fail closed before launch."""
        with patch("device_library.adapter._volume_uuid",
                   side_effect=ObservationError("AVD volume UUID unavailable")):
            result = self.lib.reconcile(include_observation=True)
        self.assert_only_avd_is_quarantined(result)
        before = sum(args[0] == "/usr/bin/env" for args in self.calls)
        with patch("device_library.adapter._volume_uuid",
                   side_effect=ObservationError("AVD volume UUID unavailable")):
            with self.assertRaises(StartOutcomeError) as error:
                self.adapter.start(self.device)
        self.assertFalse(error.exception.launch_executed)
        self.assertEqual(sum(args[0] == "/usr/bin/env" for args in self.calls), before)

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 registration")
    def test_new_registration_rejects_changed_config_before_persisting(self):
        """The approved plan requires registration to reject a stale v2 config digest."""
        path = self.root / "Rejected.avd"
        path.mkdir()
        config = path / "config.ini"
        config.write_text("AvdId=Rejected\n")
        (self.root / "Rejected.ini").write_text(f"path={path}\n")
        identity = avd_identity(path)
        config.write_text("AvdId=Changed\n")
        count_before = len(self.lib.devices())
        with self.assertRaisesRegex(Fault, "invalid_registration"):
            self.lib.register("emulator", "Rejected", {
                "avd_name": "Rejected", "avd_path": str(path),
                "avd_identity": identity, "sdk_root": "/sdk"})
        self.assertEqual(len(self.lib.devices()), count_before)

    def test_non_macos_identity_keeps_legacy_three_part_format(self):
        """The approved plan keeps the existing three-part identity on other platforms."""
        with patch("device_library.adapter.sys.platform", "linux"):
            identity = avd_identity(self.avd)
        st = os.stat(self.avd)
        digest = hashlib.sha256((self.avd / "config.ini").read_bytes()).hexdigest()
        self.assertEqual(identity, f"{st.st_dev}:{st.st_ino}:{digest}")

    def test_old_three_part_identity_stays_strict_without_migration(self):
        """The approved plan keeps legacy DEVICE:INODE:SHA256 registrations exact and unmigrated."""
        legacy_path = self.root / "Legacy.avd"
        legacy_path.mkdir()
        (legacy_path / "config.ini").write_text("AvdId=Legacy\n")
        (self.root / "Legacy.ini").write_text(f"path={legacy_path}\n")
        inode = os.stat(legacy_path).st_ino
        digest = hashlib.sha256((legacy_path / "config.ini").read_bytes()).hexdigest()
        legacy_identity = f"16777234:{inode}:{digest}"
        with patch.object(Path, "stat", self.stat_with_device(legacy_path, 16777234)):
            legacy = self.lib.register("emulator", "Legacy", {
                "avd_name": "Legacy", "avd_path": str(legacy_path),
                "avd_identity": legacy_identity, "sdk_root": "/sdk"})
        self.assertNotEqual(self.lib.device(legacy["id"])["state"], "quarantined")
        with patch.object(Path, "stat", self.stat_with_device(legacy_path, 16777233)):
            result = self.lib.reconcile(include_observation=True)
        self.assertTrue(result["capacity_trusted"])
        self.assertEqual(self.lib.device(legacy["id"])["state"], "quarantined")
        self.assertEqual(self.lib.device(legacy["id"])["spec"]["avd_identity"], legacy_identity)
        self.assertNotEqual(self.lib.device(self.device["id"])["state"], "quarantined")

    @unittest.skipUnless(sys.platform == "darwin", "macOS AVD v2 identity")
    def test_existing_offline_quarantine_survives_two_trusted_observations(self):
        """The approved plan keeps an already isolated offline v2 registration quarantined after two trusted reads."""
        with self.lib.tx():
            self.lib.db.execute("UPDATE devices SET state='quarantined' WHERE id=?",
                                (self.device["id"],))
        original_identity = self.lib.device(self.device["id"])["spec"]["avd_identity"]
        with patch.object(Path, "stat", self.stat_with_device(self.avd, 16777233)):
            for _ in range(2):
                result = self.lib.reconcile(include_observation=True)
                self.assertTrue(result["complete"], result)
                self.assertTrue(result["capacity_trusted"], result)
                self.assertFalse(result["_observation"]["device_errors"])
                self.assertEqual(self.lib.device(self.device["id"])["state"], "quarantined")
        self.assertEqual(self.lib.device(self.device["id"])["spec"]["avd_identity"], original_identity)
        self.assertFalse(any(event["type"] == "auto_unquarantined"
                             for event in self.lib.history(device=self.device["id"])))


if __name__ == "__main__":
    unittest.main()
