import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import omafans as app


class MacTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.smc = root / app.MAC_HWMON.lstrip("/").removeprefix("sys/") / "hwmon31"
        self.die = root / "devices/virtual/thermal/thermal_zone5/hwmon32"
        for path, name in [(self.smc, "macsmc_hwmon"), (self.die, "macsmc_soc_die")]:
            path.mkdir(parents=True)
            (path / "name").write_text(name)
            link = root / "class/hwmon" / path.name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(path)
        self.lease = root / "module/macsmc_hwmon/parameters/fan_lease_s"
        self.lease.parent.mkdir(parents=True)
        self.lease.write_text("120")
        self.temp = self.die / "temp1_input"
        self.temp.write_text("64000")
        node = self.smc / "of_node"
        for i in (1, 2):
            flag = node / f"fan-f{i-1}ac/apple,fan-manual-control"
            flag.parent.mkdir(parents=True)
            flag.touch()
            for field, value in dict(min=2300, max=8000-i*100, input=0, target=0).items():
                (self.smc / f"fan{i}_{field}").write_text(str(value))
        (node / "apple,fan-guard-keys").write_bytes(b"test")
        (node / "apple,fan-guard-millicelsius").write_bytes((90000).to_bytes(4, "big"))
        self.hw = app.MacHardware(root)
        self.now = 0
        self.c = app.MacController(self.hw, lambda: self.now)

    def mode(self, mode):
        return self.c.request({"command": "set", "settings": {"mode": mode, "manual_percent": 50}})

    def test_offline_zero_and_missing(self):
        self.assertEqual(self.c.status(False)["fan_rpms"], [0, 0])
        (self.smc / "fan2_input").write_text("invalid")
        self.temp.unlink()
        status = self.c.status(False)
        self.assertEqual(status["fan_rpms"], [0, None])
        self.assertIsNone(status["temperature"])
        self.assertFalse(status["control_enabled"])

    def test_manual_curve_and_expiry(self):
        self.assertTrue(self.mode("manual")["ok"])
        self.assertEqual(self.hw.fans("target"), [3950, 3900])
        self.assertTrue(self.mode("curve")["ok"])
        self.assertEqual(self.hw.fans("target"), [3160, 3120])
        self.now = 16
        self.assertTrue(self.c.tick())
        self.assertEqual(self.hw.fans("target"), [0, 0])

    def test_no_guard_no_control(self):
        self.lease.unlink()
        self.assertFalse(self.hw.control_ready())
        self.assertFalse(self.mode("manual")["ok"])
        self.assertEqual(self.hw.fans("target"), [0, 0])

    def test_partial_failure_releases_both(self):
        original = app.os.write
        def write(fd, data):
            if data == b"3900":
                raise OSError("target unavailable")
            return original(fd, data)
        with patch.object(app.os, "write", side_effect=write):
            self.assertFalse(self.mode("manual")["ok"])
        self.assertEqual(self.hw.fans("target"), [0, 0])

    def test_delayed_target_reads_never_repeat_writes(self):
        with patch.object(self.hw, "fans", side_effect=[[0, 0], [3950, 0], [3950, 3900]]), \
                patch.object(app.time, "sleep") as sleep, patch.object(app.os, "write", wraps=app.os.write) as write:
            self.assertTrue(self.hw.targets([3950, 3900]))
            self.assertEqual(write.call_count, 2)
            self.assertEqual(sleep.call_count, 2)

    def test_persistent_mismatch_requires_release(self):
        original = self.hw.fans
        def lag(field):
            values = original(field)
            if field == "target" and values[1]:
                values[1] -= 1
            return values
        with patch.object(self.hw, "fans", side_effect=lag), patch.object(app.time, "sleep") as sleep:
            reply = self.mode("manual")
        self.assertFalse(reply["ok"])
        self.assertIn("requested [3950, 3900] RPM, read [3950, 3899]", reply["error"])
        self.assertEqual(sleep.call_count, 5)
        self.assertEqual(self.hw.fans("target"), [0, 0])
        self.assertFalse(reply["control_enabled"])

    def test_write_error_retains_fan_and_errno_after_release(self):
        original = app.os.write
        def denied(fd, data):
            if data == b"3900":
                raise OSError(16, "Device or resource busy")
            return original(fd, data)
        with patch.object(app.os, "write", side_effect=denied), patch.object(app.time, "sleep") as sleep:
            reply = self.mode("manual")
        self.assertIn("fan 2 write 3900 RPM", reply["error"])
        self.assertIn("errno 16", reply["error"])
        sleep.assert_not_called()
        self.assertTrue(reply["firmware_auto"])

    def test_hot_releases(self):
        self.assertTrue(self.mode("curve")["ok"])
        self.temp.write_text("85000")
        self.assertFalse(self.c.tick())
        self.assertEqual(self.hw.fans("target"), [0, 0])

    def test_stall_releases(self):
        self.assertTrue(self.mode("manual")["ok"])
        self.now = 9
        self.assertFalse(self.c.tick())
        self.assertEqual(self.hw.fans("target"), [0, 0])
