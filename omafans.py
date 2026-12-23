#!/usr/bin/env python3
"""OmaFans local protocol and privileged ThinkPad controller (stdlib only).

The installed daemon is run with Python isolated mode. It never imports the
user's plugin code, reads user state files, or accepts paths/commands over IPC.
"""

import argparse
import glob
import json
import math
import os
import select
import signal
import socket
import stat
import struct
import sys
import time
from pathlib import Path

SOCKET_PATH = "/run/omafans/control.sock"
CONFIG_PATH = "/etc/omafans/controller.json"
FAN_CONTROL_PARAM = "/sys/module/thinkpad_acpi/parameters/fan_control"
WATCHDOG_PATH = "/sys/bus/platform/drivers/thinkpad_hwmon/fan_watchdog"
MAX_MESSAGE = 4096
IO_TIMEOUT = 0.25
CLIENT_TIMEOUT = 2.0
HEARTBEAT_TIMEOUT = 15.0
WATCHDOG_SECONDS = 45
POLL_SECONDS = 2.0
SENSOR_RECOVERY_SAMPLES = 3
OVERHEAT_MC = 92000
DEFAULT_CURVE = [[40, 30], [55, 40], [65, 60], [75, 80], [85, 100]]


def default_state():
    return {"mode": "auto", "manual_percent": 60,
            "curve": [list(row) for row in DEFAULT_CURVE]}


def heartbeat_clock():
    # Unlike CLOCK_MONOTONIC, Linux BOOTTIME includes time spent suspended.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def valid_curve(curve):
    if not isinstance(curve, list) or len(curve) != 5:
        return False
    previous_temp, previous_percent = 29, 30
    for point in curve:
        if not isinstance(point, list) or len(point) != 2:
            return False
        temp, percent = point
        if type(temp) is not int or type(percent) is not int:
            return False
        if not previous_temp < temp <= 85 or not previous_percent <= percent <= 100:
            return False
        previous_temp, previous_percent = temp, percent
    return previous_percent == 100


def validate_update(payload, previous):
    if not isinstance(payload, dict) or not payload:
        raise ValueError("Expected a nonempty settings object")
    if set(payload) - {"mode", "manual_percent", "curve"}:
        raise ValueError("Unknown setting")
    state = dict(previous)
    if "mode" in payload:
        if payload["mode"] not in ("auto", "manual", "curve"):
            raise ValueError("Invalid mode")
        state["mode"] = payload["mode"]
    if "manual_percent" in payload:
        value = payload["manual_percent"]
        if type(value) is not int or not 30 <= value <= 100:
            raise ValueError("Manual percentage must be an integer from 30 to 100")
        state["manual_percent"] = value
    if "curve" in payload:
        if not valid_curve(payload["curve"]):
            raise ValueError("Curve needs five rising temperatures (30–85), nondecreasing percentages (30–100), ending at 100")
        state["curve"] = [list(row) for row in payload["curve"]]
    return state


def decode_message(raw):
    if len(raw) > MAX_MESSAGE:
        raise ValueError("Message too large")
    def reject_constant(value):
        raise ValueError("Non-finite JSON number")
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result
    try:
        value = json.loads(raw, parse_constant=reject_constant,
                           object_pairs_hook=unique_object)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")  # noqa: TRY004 - protocol errors are ValueError
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 8:
            raise ValueError("JSON nesting is too deep")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("Non-finite JSON number")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return value


def encode_message(value):
    raw = json.dumps(value, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(raw) > MAX_MESSAGE:
        raise ValueError("Message too large")
    return raw


def receive_message(connection, timeout):
    # A total deadline prevents a slow peer extending the timeout byte by byte.
    deadline = time.monotonic() + timeout
    raw = bytearray()
    while b"\n" not in raw:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Request deadline exceeded")
        connection.settimeout(remaining)
        chunk = connection.recv(min(1024, MAX_MESSAGE + 1 - len(raw)))
        if not chunk:
            raise ValueError("Incomplete message")
        raw.extend(chunk)
        if len(raw) > MAX_MESSAGE:
            raise ValueError("Message too large")
    line, tail = raw.split(b"\n", 1)
    if tail.strip():
        raise ValueError("One request per connection")
    return decode_message(line)


def read_number(path):
    try:
        with open(path, encoding="ascii") as stream:
            return int(stream.read(64).strip())
    except (OSError, ValueError, UnicodeError):
        return None


def plausible_temperature(value):
    return type(value) is int and 0 <= value <= 125000


class Hardware:
    """Only the modern thinkpad_hwmon device is allowed to receive writes.

    CPU package and core sensors are read-only inputs for the overheat
    safeguard. Temperature curves continue to use ThinkPad temp1_input.
    """

    CPU_NAMES = {"coretemp", "k10temp"}

    def __init__(self, sysfs="/sys"):
        self.sysfs = Path(sysfs)
        self.root = None
        self.cpu_inputs = []
        self._cpu_scan = 0.0
        self._bind_thinkpad()
        self._bind_cpu()

    def _under_sysfs(self, absolute):
        return self.sysfs / Path(absolute).relative_to("/sys")

    def _hwmon_devices(self):
        found = []
        pattern = str(self.sysfs / "class/hwmon/hwmon*/name")
        for name in sorted(glob.glob(pattern)):
            try:
                device = Path(name).parent.resolve(strict=True)
                if not device.is_relative_to(self.sysfs / "devices"):
                    continue
                label = Path(name).read_text(encoding="ascii").strip()
                found.append((label, device))
            except (OSError, UnicodeError, ValueError):
                continue
        return found

    def _bind_thinkpad(self):
        self.root = None
        prefix = self.sysfs / "devices/platform/thinkpad_hwmon/hwmon"
        for label, device in self._hwmon_devices():
            try:
                if label == "thinkpad" and device.is_relative_to(prefix):
                    self.root = device
                    return
            except (OSError, ValueError):
                continue

    def _bind_cpu(self):
        inputs = []
        for label, device in self._hwmon_devices():
            if label not in self.CPU_NAMES or len(inputs) >= 16:
                continue
            for path in sorted(device.glob("temp*_input")):
                if len(inputs) >= 16:
                    break
                try:
                    if path.is_symlink() or path.parent.resolve(strict=True) != device:
                        continue
                    if path.is_file():
                        inputs.append(path)
                except OSError:
                    continue
        self.cpu_inputs = inputs
        self._cpu_scan = time.monotonic()

    def _input_trusted(self, path):
        # Trust this file only while its device name is still coretemp or k10temp.
        try:
            if path.is_symlink() or not path.is_file():
                return False
            name_path = path.parent / "name"
            if name_path.is_symlink():
                return False
            with open(name_path, encoding="ascii") as stream:
                label = stream.read(64).strip()
        except (OSError, UnicodeError):
            return False
        return label in self.CPU_NAMES

    def _ensure_thinkpad(self):
        # hwmon numbers can change across resume; follow the platform device.
        if self.root is None or not self.root.exists():
            self._bind_thinkpad()
            self._bind_cpu()

    def _ensure_cpu(self):
        if self.cpu_inputs and any(not path.exists() for path in self.cpu_inputs):
            self._bind_cpu()
            return
        if self.cpu_inputs:
            return
        # Look again on the control interval so a sensor that appears after
        # startup can feed the overheat safeguard.
        if time.monotonic() - self._cpu_scan < POLL_SECONDS:
            return
        self._bind_cpu()

    @property
    def available(self):
        self._ensure_thinkpad()
        return self.root is not None

    def control_ready(self):
        try:
            enabled = self._under_sysfs(FAN_CONTROL_PARAM).read_text(encoding="ascii").strip().lower()
            return self.available and enabled in ("1", "y")
        except (OSError, UnicodeError):
            return False

    def read(self, name):
        self._ensure_thinkpad()
        return read_number(self.root / name) if self.root else None

    def temperature(self):
        # temp1 is required. Disconnected or implausible readings fail closed.
        value = self.read("temp1_input")
        return value if plausible_temperature(value) else None

    def cpu_temperature(self):
        """Hottest current coretemp/k10temp reading, in millidegrees."""
        self._ensure_cpu()
        if self.cpu_inputs and any(not self._input_trusted(path) for path in self.cpu_inputs):
            self._bind_cpu()
        valid = []
        for path in self.cpu_inputs:
            if not self._input_trusted(path):
                continue
            value = read_number(path)
            if plausible_temperature(value):
                valid.append(value)
        return max(valid) if valid else None

    def write(self, name, value):
        self._ensure_thinkpad()
        if not self.root or name not in ("pwm1", "pwm1_enable"):
            return False
        return self._write(self.root / name, value)

    @staticmethod
    def _write(path, value):
        try:
            with open(path, "w", encoding="ascii") as stream:
                stream.write(str(value))
            return True
        except OSError:
            return False

    def watchdog(self, seconds):
        return self._write(self._under_sysfs(WATCHDOG_PATH), seconds)


class Controller:
    def __init__(self, hardware, clock=heartbeat_clock):
        self.hardware = hardware
        self.clock = clock
        self.state = default_state()
        self.last_heartbeat = None
        self.error = ""
        self.notice = ""
        self.fault = False
        self.auto_restored = False
        self.sensor_recoverable = False
        self.sensor_good_samples = 0
        self.sensor_last_sample = None

    def safe(self):
        """Prefer confirmed firmware Auto, with a watchdog-backed fallback.

        Never disarm the watchdog until automatic mode is read back. Never
        claim a fallback succeeded just because it was attempted.
        """
        hw = self.hardware
        self.state["mode"] = "auto"
        self.auto_restored = False
        auto_written = hw.write("pwm1_enable", 2)
        observed_mode = hw.read("pwm1_enable")
        if observed_mode == 2:
            self.notice = "" if auto_written else "Firmware Auto write failed; existing Auto confirmed"
            if hw.watchdog(0):
                self.auto_restored = True
                return True
            self.notice = (self.notice or "Firmware Auto confirmed") + "; watchdog disarm failed"
            return False

        auto_result = "read-back failed" if auto_written else "write failed"
        self.notice = f"Firmware Auto unavailable ({auto_result})"
        if not hw.watchdog(WATCHDOG_SECONDS):
            mode = "manual mode observed" if observed_mode == 1 else "hardware mode unconfirmed"
            self.notice += f"; watchdog arm failed; manual writes skipped; {mode}"
            return False
        self.notice += "; watchdog armed"
        if not hw.write("pwm1_enable", 1):
            self.notice += "; manual mode write failed"
            return False
        if not hw.write("pwm1", 255):
            self.notice += "; manual mode write succeeded; highest normal speed write failed"
            return False
        if hw.read("pwm1_enable") != 1 or hw.read("pwm1") != 255:
            self.notice += "; manual mode and speed writes succeeded; read-back failed"
            return False
        self.notice += "; manual mode and highest normal speed confirmed"
        return True

    def fail(self, message, sensor=False, *, restore=True):
        self.fault = True
        self.error = message
        rescued = restore and self.safe()
        # Retry sensor observation only after verified firmware Auto AND a
        # successful watchdog disarm. Manual fallback cannot safely recover.
        self.sensor_recoverable = sensor and rescued and self.auto_restored
        self.sensor_good_samples = 0
        self.sensor_last_sample = None
        if not rescued:
            self.error += f"; safety fallback failed: {self.notice}"
        elif self.notice:
            self.error += f"; {self.notice}"
        if self.sensor_recoverable:
            self.error += "; firmware Auto active; waiting for stable readings"
        print("OmaFans: " + self.error, file=sys.stderr, flush=True)
        return False

    def recover_sensor(self):
        """Observe only; never write or reset the watchdog while faulted."""
        if not self.sensor_recoverable:
            return False
        hw = self.hardware
        temperature = hw.temperature()
        now = self.clock()
        waiting = ""
        if not hw.control_ready():
            waiting = "Sensor recovery blocked: kernel fan control unavailable"
        elif hw.read("pwm1_enable") != 2:
            waiting = "Sensor recovery blocked: firmware Auto could not be confirmed"
        elif temperature is None:
            waiting = "Temperature sensor unavailable; firmware Auto active; waiting for stable readings"
        elif temperature >= OVERHEAT_MC:
            waiting = "Sensor recovery paused: high temperature; firmware Auto active"
        if waiting:
            self.sensor_good_samples = 0
            self.sensor_last_sample = None
            self.error = waiting
            return False
        age = None if self.sensor_last_sample is None else now - self.sensor_last_sample
        if age is None or not 0 <= age <= 2 * POLL_SECONDS:
            self.sensor_good_samples = 1
            self.sensor_last_sample = now
        elif age >= POLL_SECONDS:
            self.sensor_good_samples += 1
            self.sensor_last_sample = now
        if self.sensor_good_samples < SENSOR_RECOVERY_SAMPLES:
            self.error = "Temperature sensor recovering; firmware Auto active"
            return False
        self.fault = False
        self.sensor_recoverable = False
        self.state["mode"] = "auto"
        self.last_heartbeat = None
        self.error = ""
        print("OmaFans: temperature sensor recovered; firmware Auto remains active",
              file=sys.stderr, flush=True)
        return True

    def lease_current(self, now):
        return self.last_heartbeat is not None and 0 <= now - self.last_heartbeat <= HEARTBEAT_TIMEOUT

    def tick(self):
        hw = self.hardware
        if self.fault:
            # Do not re-arm or write here: a failed rescue must let the kernel
            # watchdog expire. The service has no automatic restart loop.
            return self.recover_sensor()
        if not hw.control_ready():
            return self.fail("Kernel fan control is unavailable")
        temperature = hw.temperature()
        cpu = hw.cpu_temperature()
        if not plausible_temperature(cpu):
            cpu = None
        if temperature is None:
            return self.fail("Temperature sensor unavailable", sensor=True)
        # temp1 can lag the package. A hot CPU still forces the highest normal level.
        if temperature >= OVERHEAT_MC or (cpu is not None and cpu >= OVERHEAT_MC):
            target = 100
            self.state["mode"] = "auto"
            if temperature >= OVERHEAT_MC:
                self.error = "High temperature: highest normal fan speed requested"
            else:
                self.error = "High CPU temperature: highest normal fan speed requested"
        elif self.state["mode"] == "auto" or not self.lease_current(self.clock()):
            self.error = ""
            if not self.safe():
                return self.fail("Unable to restore automatic fan control", restore=False)
            return True
        else:
            self.error = ""
            self.notice = ""
            target = self.state["manual_percent"]
            if self.state["mode"] == "curve":
                target = self.state["curve"][0][1]
                for threshold, percent in self.state["curve"]:
                    if temperature >= threshold * 1000:
                        target = percent
        # Arm before manual mode, including before an overheat override.
        if not hw.watchdog(WATCHDOG_SECONDS):
            return self.fail("Fan watchdog could not be armed")
        level = max(2, min(7, math.ceil(target * 7 / 100)))
        pwm = level * 255 // 7
        if not hw.write("pwm1_enable", 1) or not hw.write("pwm1", pwm):
            return self.fail("Fan write failed")
        if hw.read("pwm1_enable") != 1 or hw.read("pwm1") != pwm:
            return self.fail("Fan write verification failed")
        return True

    def status(self):
        hw = self.hardware
        pwm, enable = hw.read("pwm1"), hw.read("pwm1_enable")
        temp = hw.temperature()
        cpu = hw.cpu_temperature()
        if not plausible_temperature(cpu):
            cpu = None
        return {**self.state, "available": hw.available, "service": True,
                "control_enabled": hw.control_ready() and not self.fault,
                "firmware_auto": enable == 2,
                "rpm": hw.read("fan1_input"),
                "percent": round(pwm * 100 / 255) if pwm is not None and enable == 1 else None,
                "temperature": temp / 1000 if temp is not None else None,
                "cpu_temperature": cpu / 1000 if cpu is not None else None,
                "error": self.error, "notice": self.notice}

    def request(self, request):
        command = request.get("command")
        if command not in ("status", "heartbeat", "set"):
            raise ValueError("Unknown command")
        allowed = {"command", "settings"} if command == "set" else {"command"}
        if set(request) - allowed:
            raise ValueError("Unknown request field")
        if command in ("heartbeat", "set"):
            now = self.clock()
            state = self.state
            if not self.lease_current(now):
                # Preserve the settings but require an explicit mode to resume control.
                state = {**state, "mode": "auto"}
            if command == "set":
                state = validate_update(request.get("settings"), state)
                if self.fault:
                    return {**self.status(), "ok": False}
            self.state = state
            self.last_heartbeat = now
        good = self.tick() if command == "set" else not self.fault
        return {**self.status(), "ok": good}


MAC_HWMON = "/sys/devices/platform/soc@200000000/28c600000.smc/macsmc-hwmon/hwmon"


class MacHardware:
    """Read Apple SMC telemetry. Only the guarded dual-fan driver can take targets."""

    def __init__(self, sysfs="/sys"):
        self.sysfs = Path(sysfs)
        devices = dict(Hardware(sysfs)._hwmon_devices())
        self.root = devices.get("macsmc_hwmon")
        self.die = devices.get("macsmc_soc_die")
        self.available = self.root is not None
        self.target_error = ""

    def temperature(self):
        value = read_number(self.die / "temp1_input") if self.die else None
        return value if plausible_temperature(value) and value > 0 else None

    def fans(self, field):
        if not self.root:
            return [None, None]
        return [read_number(self.root / f"fan{i}_{field}") for i in (1, 2)]

    def control_ready(self, releasing=False):
        if not self.root or self.root.parent != self.sysfs / Path(MAC_HWMON).relative_to("/sys"):
            return False
        lease = read_number(self.sysfs / "module/macsmc_hwmon/parameters/fan_lease_s")
        if lease is None or (not releasing and not 10 <= lease <= 120):
            return False
        node = self.root / "of_node"
        try:
            guard = int.from_bytes((node / "apple,fan-guard-millicelsius").read_bytes(), "big")
            if not 0 < guard <= 90000 or not (node / "apple,fan-guard-keys").read_bytes():
                return False
            if (self.root / "name").read_text().strip() != "macsmc_hwmon":
                return False
        except (OSError, UnicodeError):
            return False
        return all((node / f"fan-f{i-1}ac/apple,fan-manual-control").is_file()
                   and (self.root / f"fan{i}_target").is_file()
                   and not (self.root / f"fan{i}_target").is_symlink() for i in (1, 2))

    def targets(self, values):
        self.target_error = ""
        releasing = values == [0, 0]
        if not self.control_ready(releasing=releasing):
            self.target_error = "SMC control prerequisites unavailable"
            return False
        errors = []
        for i, value in enumerate(values, 1):
            stage = "open"
            try:
                fd = os.open(self.root / f"fan{i}_target", os.O_WRONLY | os.O_NOFOLLOW | os.O_TRUNC)
                try:
                    stage = "write"
                    data = str(value).encode("ascii")
                    if os.write(fd, data) != len(data):
                        errors.append(f"fan {i} short write at {value} RPM")
                finally:
                    os.close(fd)
            except OSError as exc:
                errors.append(f"fan {i} {stage} {value} RPM: {exc.strerror or str(exc)} (errno {exc.errno})")
            if errors and not releasing:
                break
        if errors:
            self.target_error = "SMC " + "; ".join(errors)
            return False
        # Only retry reads. A rejected write must immediately trigger release.
        for attempt in range(6):
            if attempt:
                time.sleep(0.05)
            observed = self.fans("target")
            if observed == values:
                return True
        self.target_error = f"SMC requested {values} RPM, read {observed} RPM after 250 ms"
        return False


class MacController(Controller):
    """Reuse request validation and heartbeat expiry, never ThinkPad PWM writes."""

    def __init__(self, hardware, clock=heartbeat_clock):
        super().__init__(hardware, clock)
        self.started = None

    def safe(self):
        self.started = None
        self.state["mode"] = "auto"
        self.last_heartbeat = None
        self.auto_restored = self.hardware.targets([0, 0])
        self.notice = "" if self.auto_restored else "SMC release unconfirmed: " + self.hardware.target_error
        return self.auto_restored

    def tick(self):
        hw = self.hardware
        if self.fault:
            if not self.auto_restored:
                self.safe()
            return False
        if self.state["mode"] == "auto" or not self.lease_current(self.clock()):
            if self.auto_restored and hw.fans("target") == [0, 0]:
                return True
            return self.safe() or self.fail("SMC release failed", restore=False)
        temp = hw.temperature()
        if temp is None or temp >= 85000:
            return self.fail("SoC temperature missing or high")
        limits = list(zip(hw.fans("min"), hw.fans("max"), hw.fans("input")))
        if any(None in row or not (0 < row[0] < row[1] <= 20000 and 0 <= row[2] <= 20000)
               for row in limits):
            return self.fail("Invalid fan telemetry")
        now = self.clock()
        if self.started is None:
            self.started = now
        elif now - self.started >= 8 and any(speed == 0 for _, _, speed in limits):
            return self.fail("Fan did not spin up")
        percent = self.state["manual_percent"]
        if self.state["mode"] == "curve":
            percent = self.state["curve"][0][1]
            for threshold, duty in self.state["curve"]:
                if temp >= threshold * 1000:
                    percent = duty
        values = [max(low, math.ceil(high * percent / 100)) for low, high, _ in limits]
        self.auto_restored = False
        if not hw.targets(values):
            return self.fail(hw.target_error)
        return True

    def status(self, online=True):
        hw = self.hardware
        fans = [v if v is not None and 0 <= v <= 20000 else None for v in hw.fans("input")]
        temp = hw.temperature()
        targets = hw.fans("target")
        return {**self.state, "backend": "macsmc", "service": online,
                "available": any(v is not None for v in fans) or temp is not None,
                "control_enabled": online and not self.fault and hw.control_ready() and
                                   temp is not None and temp < 85000 and None not in fans,
                "firmware_auto": targets == [0, 0], "fan_rpms": fans,
                "rpm": max((v for v in fans if v is not None), default=None),
                "temperature": temp / 1000 if temp is not None else None,
                "percent": None, "cpu_temperature": None, "error": self.error,
                "notice": self.notice if online else "Monitoring only · Apple SMC"}


def read_config(path=CONFIG_PATH):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError("Controller configuration must be a private root-owned regular file")
        if info.st_size > MAX_MESSAGE:
            raise ValueError("Controller configuration is too large")
        config = decode_message(os.read(fd, MAX_MESSAGE + 1))
    finally:
        os.close(fd)
    if set(config) != {"uid", "gid"} or any(type(v) is not int or v <= 0 for v in config.values()):
        raise ValueError("Invalid controller UID/GID")
    return config


def peer_uid(connection):
    # uid_t is unsigned. A signed unpack would reject an account above 2**31 - 1.
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3I"))
    _, uid, _ = struct.unpack("3I", credentials)
    return uid


def handle_connection(connection, controller, allowed_uid):
    with connection:
        try:
            if peer_uid(connection) != allowed_uid:
                return
            request = receive_message(connection, IO_TIMEOUT)
            response = controller.request(request)
        except (ValueError, OSError):
            response = {"ok": False, "error": "Invalid or incomplete request"}
        try:
            connection.settimeout(IO_TIMEOUT)
            connection.sendall(encode_message(response))
        except OSError:
            return


def drain_wakeup(fd):
    try:
        while os.read(fd, 256):
            pass
    except (BlockingIOError, InterruptedError):
        return


def serve(mac=False):
    if os.geteuid() != 0:
        raise ValueError("The daemon must be started by its system service")
    config = read_config()
    hw = MacHardware() if mac else Hardware()
    if mac and not hw.control_ready():
        raise ValueError("Guarded dual-fan Apple SMC required")
    if not hw.control_ready():
        raise ValueError("Compatible ThinkPad hardware and fan_control=1 are required")
    runtime = Path(SOCKET_PATH).parent
    info = runtime.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Unsafe runtime directory")
    controller = MacController(hw) if mac else Controller(hw)
    if not controller.tick() and not controller.sensor_recoverable:
        raise ValueError(controller.error)
    running = True
    def stop(signum, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    wake_read = wake_write = None
    safe = False
    try:
        # Sleep until the next control tick or a connection. A signal wakeup
        # pipe makes SIGTERM return immediately, so stop does not need a
        # short idle poll.
        wake_read, wake_write = os.pipe()
        os.set_blocking(wake_read, False)
        os.set_blocking(wake_write, False)
        signal.set_wakeup_fd(wake_write)
        # systemd owns this private, root-writable runtime directory.
        Path(SOCKET_PATH).unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(SOCKET_PATH)
            # The root-owned parent prevents socket replacement. Only the
            # selected user can connect; SO_PEERCRED independently authenticates
            # both ends even if that trusted user changes the inode's mode.
            # Set the mode while still owner: the service deliberately lacks
            # CAP_FOWNER after ownership is transferred to the desktop user.
            os.chmod(SOCKET_PATH, 0o600)
            os.chown(SOCKET_PATH, config["uid"], config["gid"])
            listener.listen(4)
            next_tick = time.monotonic()
            while running:
                now = time.monotonic()
                if now >= next_tick:
                    controller.tick()
                    next_tick = time.monotonic() + POLL_SECONDS
                timeout = max(0.0, next_tick - time.monotonic())
                readable, _, _ = select.select([listener, wake_read], [], [], timeout)
                if wake_read in readable:
                    drain_wakeup(wake_read)
                if listener in readable and running:
                    connection, _ = listener.accept()
                    handle_connection(connection, controller, config["uid"])
    finally:
        try:
            if wake_write is not None:
                signal.set_wakeup_fd(-1)
                os.close(wake_read)
                os.close(wake_write)
        finally:
            safe = controller.safe()
            Path(SOCKET_PATH).unlink(missing_ok=True)
            if not safe:
                print(f"OmaFans: safety fallback failed during shutdown: {controller.notice}", file=sys.stderr)
    return 0 if safe else 1


def offline_status():
    hw = Hardware()
    if not hw.available:
        smc = MacHardware()
        if smc.available:
            return MacController(smc).status(online=False)
    result = Controller(hw).status()
    result.update(service=False, control_enabled=False, mode="auto", error="",
                  notice="OmaFans daemon unavailable; monitoring only")
    enable = hw.read("pwm1_enable")
    if enable == 1:
        result["mode"] = "manual"
    return result


def client_request(request, path=SOCKET_PATH):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(CLIENT_TIMEOUT)
        connection.connect(path)
        # Prevent a replaced, unprivileged local socket impersonating the daemon.
        if peer_uid(connection) != 0:
            raise ValueError("Daemon is not root-owned")
        connection.sendall(encode_message(request))
        return receive_message(connection, CLIENT_TIMEOUT)


def client_arguments(command, settings):
    if command not in ("status", "heartbeat", "set"):
        raise ValueError("Use status, heartbeat, or set JSON")
    if command != "set":
        if settings is not None:
            raise ValueError("Unexpected settings")
        return [command]
    return [command, "{}" if settings is None else settings]


def client_main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else "status"
    try:
        if command not in ("status", "heartbeat", "set") or len(args) > (2 if command == "set" else 1):
            raise ValueError("Use status, heartbeat, or set JSON")
        request = {"command": command}
        if command == "set":
            payload = decode_message((args[1] if len(args) == 2 else "{}").encode())
            validate_update(payload, default_state())
            request["settings"] = payload
        try:
            response = client_request(request)
        except ValueError as exc:
            if str(exc) == "Daemon is not root-owned":
                print('{"ok":false,"error":"Refusing an untrusted local socket"}')
                return 1
            response = offline_status()
            response["ok"] = command != "set"
            if command == "set":
                response["error"] = "Control unavailable; settings were not applied"
        except OSError:
            response = offline_status()
            response["ok"] = command != "set"
            if command == "set":
                response["error"] = "Control unavailable; settings were not applied"
        print(encode_message(response).decode(), end="")
        return 0 if response.get("ok", True) else 1
    except ValueError as exc:
        detail = " ".join(str(exc).split())[:250] or "Invalid request"
        print(json.dumps({"ok": False, "error": detail}))
        return 1
    except OSError:
        print('{"ok":false,"error":"Invalid request"}')
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "release", "status", "heartbeat", "set"))
    parser.add_argument("--mac", action="store_true")
    parser.add_argument("settings", nargs="?")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command in ("status", "heartbeat", "set"):
            return client_main(client_arguments(args.command, args.settings))
        if os.geteuid() != 0:
            raise ValueError("Root privileges required for the system daemon")
        if args.command == "release":
            mac = args.mac
            hw = MacHardware() if mac else Hardware()
            if not hw.available:
                return 0
            controller = MacController(hw) if mac else Controller(hw)
            safe = controller.safe()
            if controller.notice:
                print(f"OmaFans: {controller.notice}", file=sys.stderr)
            return 0 if safe else 1
        return serve(mac=True) if args.mac else serve()
    except (ValueError, OSError) as exc:
        print(f"OmaFans: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Site hooks run before the first line of this file. The flag has to be
    # present on the initial command; refusing here stops a manual start that
    # omitted it from opening the socket or writing the fan.
    if not (sys.flags.isolated and sys.flags.no_site):
        print("OmaFans: start this program with python3 -I -S", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(main())
