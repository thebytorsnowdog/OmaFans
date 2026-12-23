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
