# OmaFans

[![Checks](https://github.com/thebytorsnowdog/OmaFans/actions/workflows/checks.yml/badge.svg)](https://github.com/thebytorsnowdog/OmaFans/actions/workflows/checks.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## Apple Silicon option (mac-smc branch)

This branch adds Apple SMC monitoring to the Omarchy 4 bar. The widget
shows the faster fan's RPM and SoC temperature. Open it for both speeds.
Zero RPM is a valid reading. A missing reading is shown as unavailable.
The ThinkPad instructions below apply only to ThinkPads.

### Install or update the Mac widget

From a checkout of the `mac-smc` branch, run `bash scripts/mac-widget.sh`.
The script backs up an existing standalone copy, keeps the same plugin ID
and restarts the shell. It does not install a daemon. Check the readings
with `python3 -I -S omafans.py status` and `omarchy-shell community.omafans.service status`.
To restore a previous standalone copy, disable the plugin, move the new
folder aside, restore the printed backup to the same location and enable it again.

### Optional Mac controls

**Experimental.** Monitoring was checked on a 14-inch M5 Max MacBook Pro
running Linux 7.3.0-1-93-ARCH. Manual and Curve have fixture tests only.
No physical target changes, thermal stress, suspend or recovery tests have
been performed. A wrong setting can overheat or damage the computer.
Keep firmware control unless you have reviewed and tested the driver.
Never run two fan controllers.

Control is restricted to the dual-fan SMC platform path in this branch,
with the kernel target lease and device-tree thermal guard present.
The two targets are calculated independently as a percentage of each
fan's maximum RPM, clamped to its minimum. Curve uses the SoC die sensor.
Auto requests zero targets, which this driver uses to release control.
The app checks the target read-back. This does not prove physical cooling.
Expired widget heartbeats request Auto after 15 seconds. If the daemon
dies, its stop hook requests Auto and the kernel lease is a separate
fallback. Missing or high SoC readings (85°C or above), stalled fans or
write failures during control trigger a release attempt and latch a fault.
Check the system journal and sensors before restarting after a fault.

To opt in, follow [Verify the release inputs and run setup](#verify-the-release-inputs-and-run-setup)
with the exact files from this branch. Replace the entire action line with
`action=(install --user "$(id -un)" --mac)`. Never enable the ThinkPad
kernel option on a Mac. Setup enables the service at boot. Start it with
`sudo systemctl start omafans.service` and verify the status reports
`backend=macsmc`, both fan readings and firmware Auto before changing mode.
To stop and disable it, use `sudo systemctl disable --now omafans.service`.
Check both targets and the journal for release errors. The ThinkPad
recovery commands below do not apply to Apple hardware.

## ThinkPad edition

ThinkPad fan monitoring and control for the Omarchy 4 Quattro bar.

OmaFans keeps the fan's RPM, temperature and mode in the bar, with a popup for
firmware **Auto**, **Manual** duty and a five-point **Temperature curve**.
It follows the active Omarchy theme and supports keyboard navigation.

![OmaFans temperature-curve panel](preview.png)

*Actual Omarchy panel with [fictional demo readings](demo/README.md).*

**Experimental, ThinkPad-specific software.** This is an independently
maintained community plugin, unaffiliated with Omarchy or Lenovo. It is not a
universal laptop fan controller. The daemon and widget are running on a
ThinkPad T480s, with real fan writes, heartbeat expiry, kernel watchdog firing
and service stop/restart checked. See the [measured hardware results](docs/hardware-validation.md).
One deep sleep/resume check passed: after a temporary sensor gap, control became
available 8.27 seconds after waking, while firmware Auto remained active throughout.
A real reboot also passed: the service and widget started with working sensors
and control in firmware Auto; fresh Curve and Auto requests worked afterward.
Other models remain untested.
**Sustained thermal stress has not passed:** full and reduced CPU-load attempts
stopped at preset temperature limits. Fan response and sensor availability were
observed, but these short runs do not establish adequate cooling under sustained
load. The displayed ThinkPad sensor can lag the hottest CPU reading; at 92°C
the override requests level 7 for ThinkPad `temp1_input` or a hot `coretemp`
or `k10temp` reading, not only the ThinkPad sensor.
Start with monitoring, review the code, and assess your hardware before enabling
control. See [verification scope](docs/SECURITY_REVIEW.md).

> [!WARNING]
> **Use at your own risk. No warranty** (see [LICENSE](LICENSE)).
> Fan control needs the `thinkpad_acpi fan_control=1` kernel option, which lets
> software override the firmware's own fan management. A wrong setting, bug or
> sensor fault can let the laptop **overheat**, throttle or suffer hardware damage.
> Control is tested only on a ThinkPad T480s. On that machine the kernel watchdog
> kept an already-selected level 7 when it expired, rather than switching to Auto.
>
> **Return to firmware Auto:** `sudo systemctl stop omafans.service` (the service
> releases control on stop). If the daemon is not responding, run
> `echo level auto | sudo tee /proc/acpi/ibm/fan`. To disable control completely,
> follow [Remove](#remove) and reboot.
>
> **Overheat safeguard limit:** at 92°C on ThinkPad `temp1_input` **or** a
> trusted CPU sensor (`coretemp` / `k10temp`), OmaFans requests level 7, the
> highest *normal* level. The curve and the temperature shown as the ThinkPad
> reading still use `temp1_input` only. It does not use the driver's
> disengaged/full-speed mode, because OmaFans deliberately never bypasses
> the firmware's fan regulation (see [SECURITY.md](SECURITY.md)). Level 7 may
> therefore be slower than the fan's absolute maximum.
>
> **Hardware testing so far (ThinkPad T480s only):** one real suspend/resume
> cycle and one real reboot passed. **Sustained thermal stress has NOT passed**:
> CPU-load attempts stopped at preset temperature limits. Other models are untested.
>
> **The 92°C override is not a guarantee of adequate cooling.** On 0.1.1 it
> read only ThinkPad `temp1_input`, which lagged the CPU: the CPU reached
> 96°C while that sensor read 70°C. 0.1.2 also watches `coretemp` and
> `k10temp`, but that path has fixture coverage only. It still does not
> prove sustained cooling, secondary fans, or every sensor on the machine.

## Quick start

```bash
# 1. Monitoring only (no root, no kernel changes)
omarchy plugin add https://github.com/thebytorsnowdog/OmaFans.git
omarchy plugin enable community.omafans --section right
```

For the privileged component, follow [Optional fan control](#optional-fan-control).
To uninstall, see [Remove](#remove).

## Requirements

- Omarchy 4 Quattro with its `qs.Ui` and `qs.Commons` interfaces. Host validation
  targets Omarchy **4.0.4-1**; compatibility with other versions is unverified.
- Python **3.10+**, Linux with systemd, and a compatible ThinkPad exposing the
  modern `thinkpad_hwmon` device with `temp1_input`, `fan1_input`, `pwm1` and
  `pwm1_enable`.
- For control: `thinkpad_acpi fan_control=1`, a writable kernel `fan_watchdog`
  interface, and the separately installed root daemon.

The runtime uses only Python's standard library, Qt/Quickshell and the Omarchy
UI already installed on the host. There are no pip runtime dependencies,
online accounts, telemetry, HTTP listeners or runtime downloads. The widget
launches the client with `/usr/bin/python3 -I -S`. `-I` skips user-site
packages and `PYTHON*` variables. `-S` skips system site startup, including
`sitecustomize` and `import` lines in `.pth` files.

## Supported hardware

| Model | Monitoring | Control | Notes |
| --- | --- | --- | --- |
| ThinkPad T480s | Tested | Tested (live writes, heartbeat expiry, watchdog, stop/restart) | [Results](docs/hardware-validation.md) |
| Other ThinkPads with `thinkpad_hwmon` (`temp1_input`, `fan1_input`, `pwm1`, `pwm1_enable`) | Expected | Untested | Reports welcome |
| Non-ThinkPad laptops | Not supported | Not supported | |

## Install the widget (monitoring first)

Review this repository, then add it using Omarchy:

```bash
omarchy plugin add https://github.com/thebytorsnowdog/OmaFans.git
omarchy plugin enable community.omafans --section right
```

The widget reads supported sensors without administrator privileges. It stays
in monitoring mode when its daemon is absent. Adding or enabling the plugin
does not install a service or enable kernel fan control.

## Optional fan control

Only one fan controller should run. Disable any existing controller before
starting OmaFans. The installer refuses installation while a known conflicting
service is active. Unknown controllers and firmware-specific behaviour cannot
be detected reliably.

### Verify the release inputs and run setup

Obtain the expected SHA-256 digests for `scripts/setup.py`, `omafans.py` and
`system/omafans.service` through a trusted channel for the same release, or
derive them from an independently authenticated copy of that release. A digest
calculated only from the plugin checkout cannot establish its provenance.
Inspect all three files after verifying them. Stop if a trusted reference is
unavailable or any check fails.

Run this block in Bash from the directory containing those release files.
Replace the three placeholders with the trusted digests. The block verifies
the files without elevation, previews the install, then verifies the exact
copies in a private root-owned directory before running any project code as
root. Omit `--enable-kernel-control` if the kernel setting is already active.

```bash
(
  set -euo pipefail
  checksums=$(cat <<'SUMS'
SETUP_SHA256  scripts/setup.py
DAEMON_SHA256  omafans.py
UNIT_SHA256  system/omafans.service
SUMS
  )
  action=(install --user "$(id -un)" --enable-kernel-control)
  printf '%s\n' "$checksums" | /usr/bin/sha256sum --check --strict
  /usr/bin/python3 -I -S scripts/setup.py "${action[@]}" --dry-run

  release=$(sudo /usr/bin/mktemp -d /root/omafans-release.XXXXXXXXXX)
  trap 'sudo /usr/bin/rm -rf -- "$release"' EXIT
  sudo /usr/bin/install -d -m 0700 "$release/scripts" "$release/system"
  sudo /usr/bin/install -m 0644 scripts/setup.py "$release/scripts/setup.py"
  sudo /usr/bin/install -m 0644 omafans.py "$release/omafans.py"
  sudo /usr/bin/install -m 0644 system/omafans.service "$release/system/omafans.service"
  printf '%s\n' "$checksums" | sudo /usr/bin/sh -c \
    'cd "$1" && exec /usr/bin/sha256sum --check --strict' sh "$release"
  sudo /usr/bin/python3 -I -S "$release/scripts/setup.py" "${action[@]}"
)
```

Setup enables OmaFans for the next boot. Reboot to apply the kernel option if
you installed it. If kernel fan control is already enabled, you can start
OmaFans manually before the next boot:

```bash
sudo systemctl start omafans.service
systemctl status omafans.service
```

The daemon authorises exactly the desktop account chosen during installation.
There are no passwordless sudo rules, polkit grants or world-writable hardware
files. Installation records only the account's numeric UID and primary GID in
a private root-owned configuration on that machine.

## Use

Click the bar widget to open it. Choose Auto, Manual, or Curve. Manual targets
range from 30–100%; curve temperatures must rise from 30–85°C, percentages must
not decrease, and the final point must be 100%. Press **Apply curve** after
editing. In the popup, `A`, `M` and `C` select modes; arrow keys navigate.

ThinkPad firmware exposes discrete levels. OmaFans rounds a target up to the
next supported level; a 30% target can therefore read back as about 43%. The
bar's duty reading is the driver's reported level, not a measured fraction of
maximum RPM. The temperature curve is stepped, not interpolated.

Manual requests and curve edits live in daemon memory. Restarting the daemon
returns to Auto and the default curve. The widget sends a heartbeat every
three seconds; after a 15-second lapse, the next controller tick (within about
two seconds) returns to Auto. A later heartbeat or a settings update without
an explicit mode selection cannot resume expired Manual or Curve control.
Closing the popup leaves control active; disabling the plugin stops its
heartbeat.

The daemon arms a 45-second kernel watchdog before every manual operation.
Its recovery is driver-specific: on the tested T480s, expiry preserved an
already-selected highest normal level 7 rather than switching it to Auto.
Invalid sensor data or a failed watchdog/write/read-back latches a fault and
attempts firmware Auto. If Auto cannot be confirmed, the daemon must arm the
watchdog successfully before selecting manual mode and requesting the highest
normal speed. It reports failed writes or read-back and stops retrying hardware
writes after a fault, allowing an armed watchdog to expire. A temporary
temperature-sensor failure can recover only if firmware
Auto was verified and watchdog disarming succeeded: three valid readings below
92°C, at least two seconds apart with no gap over four seconds, must confirm
Auto remains active. Control then becomes available in **Auto**; choose Manual
or Curve again to resume it. Recovery makes no hardware writes. Other faults,
including failed recovery or a highest-speed fallback, require diagnosis and
an explicit service restart. There is no automatic daemon restart loop.

At ThinkPad `temp1_input` or a trusted CPU sensor (`coretemp` or `k10temp`)
of at least 92°C, the daemon requests the highest **normal** fan level
(255/level 7), even without a current heartbeat. This is not the driver's
disengaged/full-speed mode. The curve still follows `temp1_input` only.
Other components, sensor mappings, fan failure and actual cooling effectiveness
are not monitored. No software safeguard guarantees adequate cooling.

For read-only diagnostics:

```bash
python3 fanctl.py status
omarchy-shell community.omafans.service status
```

IPC `set` returns `queued` when the helper has accepted the request. An Auto
request takes priority over other queued settings and is sent when the active
helper exits, even after a timeout. While confirmation is pending, the widget
uses read-only status requests in place of lease-renewing heartbeats. The
widget reports whether firmware Auto was confirmed and shows failures in the
panel.

## Update

```bash
omarchy plugin update community.omafans
```

The shell plugin and root-owned daemon update separately. To update the daemon,
repeat verification and setup without `--enable-kernel-control`. The installer
stages the files before stopping a running OmaFans daemon. If replacement,
systemd reload or enablement fails, it restores the prior files and boot
enablement, then attempts to reload systemd again. A daemon stopped during
setup can be started manually before the next boot.

## Remove

If the system component was installed, remove it **before** the plugin.
Repeat [release verification and setup](#verify-the-release-inputs-and-run-setup)
with `action=(remove)` in the Bash block. Then remove the widget:

```bash
omarchy plugin remove community.omafans
```

Removal stops the daemon, checks its reported stop result, removes the known
installed files, and reloads systemd. If shutdown fails, files remain for
recovery. Reboot after removal to clear any kernel option installed by OmaFans.
Removing only the widget leaves the separately installed service behind; the
missing heartbeat returns it to Auto.

Installed system files:

| Path | Purpose |
| --- | --- |
| `/usr/local/lib/omafans/omafans.py` | Root-owned controller code |
| `/etc/omafans/controller.json` | Mode 0600; authorized numeric UID/GID |
| `/etc/systemd/system/omafans.service` | Hardened system service |
| `/etc/modprobe.d/omafans.conf` | Only with explicit kernel opt-in |
| `/run/omafans/control.sock` | Ephemeral Unix socket managed by the service |

System journal records can remain under the machine's normal retention policy.
OmaFans does not persist user settings or credentials. It writes only the
ThinkPad PWM controls and watchdog at runtime. The QML service launches the
unprivileged Python helper; it never invokes privilege elevation.

## Troubleshooting

- **The widget shows monitoring only.** Either the daemon is not installed or running
  (`systemctl status omafans.service`), or `fan_control=1` is not active yet (reboot
  after `--enable-kernel-control`).
- **A 30% target reads about 43%.** That is expected. Firmware levels are discrete, so
  OmaFans rounds up to the next level.
- **The service reports a fault.** It has already tried to return to Auto and has stopped
  writing. Check `journalctl -u omafans.service`, then restart the service yourself.
- **The installer refuses to install.** Another fan controller (such as thinkfan or
  fancontrol) is active. Disable it first.

## Development and security

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest -v test_audit_regression
python3 scripts/check_release.py
omarchy plugin validate .
```

The CI workflow also runs QML fixture tests, Bandit and Gitleaks against Git
history. Fixtures never write real hardware. See [SECURITY.md](SECURITY.md) for
the trust model and reporting procedure, and [docs/SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md)
for tested scope and limitations. Scans are not a security certification.

The [MIT licence](LICENSE) covers this repository. Qt, Quickshell, Omarchy, Python and
Linux remain separate system dependencies under their respective licenses;
no copies of their source code are bundled.

Report compatibility and ordinary bugs through the repository's Issues tab, and see [CONTRIBUTING.md](CONTRIBUTING.md).
Before sharing diagnostics, remove usernames, home paths, serial numbers and
other identifying details.
