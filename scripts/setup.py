#!/usr/bin/env python3
"""Explicit install/remove for the privileged component; never run by QML."""
import argparse
import fcntl
import json
import os
import pwd
import stat

# Only a fixed systemctl executable and fixed argument arrays are used below.
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

SETUP_SCRIPT = Path(__file__).absolute()
SOURCE = SETUP_SCRIPT.parent.parent
LIB = Path("/usr/local/lib/omafans")
CONFIG = Path("/etc/omafans")
UNIT = Path("/etc/systemd/system/omafans.service")
MODPROBE = Path("/etc/modprobe.d/omafans.conf")
KERNEL_OPTION = b"# Managed by OmaFans\noptions thinkpad_acpi fan_control=1\n"
CONFLICTS = ("thinkfan", "fancontrol", "nbfc", "nbfc_service", "omarchy-fanctl")


def systemctl(*args, check=True):
    # Callers supply literal service operations; no shell or user arguments.
    return subprocess.run(  # nosec B603
        ["/usr/bin/systemctl", *args], check=check, timeout=30,
        stdin=subprocess.DEVNULL, capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
    )


def safe_directory(path, *, created=None, require_existing=False):
    # All ancestors must already be trusted; never follow a redirected directory.
    for parent in reversed((path, *path.parents)):
        if not parent.exists() and not parent.is_symlink():
            if require_existing:
                raise ValueError(f"Required directory is missing: {parent}")
            parent.mkdir(mode=0o755)
            if created is not None:
                created.append(parent)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Installation directory is not root-owned and protected")


def safe_destination(path):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ValueError("Unsafe installation destination")


def stage_file(path, data, mode):
    fd, temporary = tempfile.mkstemp(prefix=".omafans-", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, KeyboardInterrupt):
        temporary_path.unlink(missing_ok=True)
        raise
    return temporary_path


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def publish_install(files):
    created = []
    staged = {}
    backups = {}
    published = []
    failure = None
    cleanup_errors = []
    boot_link = UNIT.parent / "multi-user.target.wants" / UNIT.name
    enable_attempted = False
    try:
        for path in files:
            safe_directory(path.parent, created=created)
            safe_destination(path)
        if MODPROBE in files and MODPROBE.exists() and MODPROBE.read_bytes() != KERNEL_OPTION:
            raise ValueError("Refusing to overwrite an unmanaged modprobe file")
        for path, (data, mode) in files.items():
            staged[path] = stage_file(path, data, mode)

        active = systemctl("is-active", "--quiet", "omafans.service", check=False)
        if active.returncode == 0:
            systemctl("stop", "omafans.service")
        elif active.returncode not in (3, 4):
            raise ValueError("Unable to inspect existing OmaFans service")
        for path, temporary in staged.items():
            if path.exists():
                # Preserve the original inode and metadata after the daemon has stopped.
                backup = temporary.with_suffix(".old")
                os.link(path, backup)
                backups[path] = backup
        for path, temporary in staged.items():
            os.replace(temporary, path)
            published.append(path)
            sync_directory(path.parent)
        systemctl("daemon-reload")
        # Enable can create the boot link before returning an error. Record the
        # existing link so rollback never removes prior boot enablement.
        wants_existed = boot_link.parent.exists() or boot_link.parent.is_symlink()
        if wants_existed:
            safe_directory(boot_link.parent, require_existing=True)
        link_existed = boot_link.exists() or boot_link.is_symlink()
        enable_attempted = True
        systemctl("enable", "omafans.service")
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        failure = exc
        if enable_attempted:
            try:
                if not link_existed and boot_link.is_symlink():
                    target = boot_link.parent / boot_link.readlink()
                    if Path(os.path.abspath(target)) == UNIT:
                        boot_link.unlink()
                        sync_directory(boot_link.parent)
                if not wants_existed and boot_link.parent.is_dir() and not any(boot_link.parent.iterdir()):
                    created.append(boot_link.parent)
            except OSError as error:
                cleanup_errors.append(f"restoring boot enablement: {error}")
        for path in reversed(published):
            backup = backups.pop(path, None)
            try:
                if backup is None:
                    path.unlink()
                else:
                    os.replace(backup, path)
                sync_directory(path.parent)
            except OSError as error:
                cleanup_errors.append(f"restoring {path}: {error}")

    for temporary in (*staged.values(), *backups.values()):
        try:
            temporary.unlink(missing_ok=True)
        except OSError as error:
            cleanup_errors.append(f"removing {temporary}: {error}")
    if failure is not None:
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError as error:
                cleanup_errors.append(f"removing {directory}: {error}")
        if published:
            try:
                systemctl("daemon-reload")
            except (OSError, subprocess.SubprocessError) as error:
                cleanup_errors.append(f"reloading systemd after rollback: {error}")
        if cleanup_errors:
            raise ValueError(f"{failure}. Rollback incomplete: {'; '.join(cleanup_errors)}") from failure
        raise failure
    if cleanup_errors:
        raise ValueError(f"Files installed, but cleanup failed: {'; '.join(cleanup_errors)}")


def install(user, enable_kernel, dry_run, mac=False):
    account = pwd.getpwnam(user)
    if account.pw_uid == 0 or account.pw_gid == 0:
        raise ValueError("Choose an unprivileged desktop account")
    files = {
        LIB / "omafans.py": ((SOURCE / "omafans.py").read_bytes(), 0o644),
        CONFIG / "controller.json": (json.dumps({"uid": account.pw_uid, "gid": account.pw_gid}).encode() + b"\n", 0o600),
        UNIT: ((SOURCE / "system/omafans.service").read_bytes(), 0o644),
    }
    if mac:
        if enable_kernel:
            raise ValueError("The ThinkPad kernel option cannot be used on a Mac")
        unit = files[UNIT][0].decode().replace("ThinkPad", "Apple SMC")
        unit = unit.replace("omafans.py serve\n", "omafans.py serve --mac\n")
        unit = unit.replace("omafans.py release\n", "omafans.py release --mac\n")
        unit = "\n".join(line for line in unit.splitlines() if not line.startswith("ReadWritePaths="))
        unit = unit.replace("ReadOnlyPaths=/sys", "ReadOnlyPaths=/sys\n"
                            "ReadWritePaths=/sys/devices/platform/soc@200000000/28c600000.smc/macsmc-hwmon/hwmon")
        if unit.count(" --mac\n") != 2:
            raise ValueError("Unexpected system service template")
        files[UNIT] = ((unit + "\n").encode(), 0o644)
        print("Apple SMC dual-fan controller (experimental)")
    if enable_kernel:
        files[MODPROBE] = (KERNEL_OPTION, 0o644)
    for path in files:
        print(f"Install {path}")
    if dry_run:
        print("Dry run: no files or services changed")
        return
    for name in CONFLICTS:
        result = systemctl("is-active", "--quiet", name + ".service", check=False)
        if result.returncode == 0:
            raise ValueError("Another fan controller is active; disable it before installing OmaFans")
        if result.returncode not in (3, 4):
            raise ValueError("Unable to verify conflicting fan controllers")
    publish_install(files)
    print("Installed and enabled for the next boot. To run OmaFans before then, start omafans.service manually.")
    if enable_kernel:
        print("Kernel option installed. Reboot to apply; do not unload the driver on a running laptop.")


def remove(dry_run):
    paths = (UNIT, CONFIG / "controller.json", LIB / "omafans.py", MODPROBE)
    for path in paths:
        print(f"Remove if managed: {path}")
    if dry_run:
        print("Dry run: no files or services changed")
        return
    for path in paths:
        if path.parent.exists():
            safe_directory(path.parent)
        safe_destination(path)
    leave_modprobe = MODPROBE.exists() and MODPROBE.read_bytes() != KERNEL_OPTION
    managed_kernel = MODPROBE.exists() and not leave_modprobe
    if leave_modprobe:
        print(f"Leaving unmanaged modprobe file in place: {MODPROBE}")
    if UNIT.exists():
        systemctl("disable", "--now", "omafans.service")
        status = systemctl("is-active", "--quiet", "omafans.service", check=False)
        if status.returncode not in (3, 4):
            raise ValueError("Cannot verify daemon stopped; files retained")
        # ExecStopPost must have returned control successfully.
        result = systemctl("show", "omafans.service", "--property=Result", "--value")
        if result.stdout.strip() != b"success":
            raise ValueError("Service stop reported a failure; files retained for recovery")
    for path in paths:
        if leave_modprobe and path == MODPROBE:
            continue
        path.unlink(missing_ok=True)
    for path in (LIB, CONFIG):
        if path.exists() and not any(path.iterdir()):
            path.rmdir()
    systemctl("daemon-reload")
    if leave_modprobe:
        print("Removed the system component. The unmanaged modprobe file was kept, so its kernel option is unchanged. Remove the shell plugin separately.")
    elif managed_kernel:
        print("Removed the system component. Reboot to clear its kernel option; remove the shell plugin separately.")
    else:
        print("Removed the system component. No OmaFans kernel option file was present. Remove the shell plugin separately.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "remove"))
    parser.add_argument("--user", help="Desktop account allowed to control the fan (required for install)")
    parser.add_argument("--enable-kernel-control", action="store_true")
    parser.add_argument("--mac", action="store_true", help="Guarded Apple SMC dual-fan controller")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "install" and not args.user:
        parser.error("install requires --user")
    if args.action == "remove" and (args.user or args.enable_kernel_control or args.mac):
        parser.error("remove accepts only --dry-run")
    # Same limit as the daemon: a root installer must not be the process that
    # already imported site. -S has to be on the command that started Python.
    if os.geteuid() == 0 and not (sys.flags.isolated and sys.flags.no_site):
        print("Setup failed: privileged setup must be started with /usr/bin/python3 -I -S", file=sys.stderr)
        return 1
    if not args.dry_run and os.geteuid() != 0:
        parser.error("Run the reviewed setup script as root, or use --dry-run")
    try:
        if args.dry_run:
            if args.action == "install":
                install(args.user, args.enable_kernel_control, True, args.mac)
            else:
                remove(True)
            return 0
        inputs = [SETUP_SCRIPT]
        if args.action == "install":
            inputs.extend((SOURCE / "omafans.py", SOURCE / "system/omafans.service"))
        for path in inputs:
            safe_directory(path.parent, require_existing=True)
            safe_destination(path)
        # Serialise privileged install and removal across separate invocations.
        safe_directory(UNIT.parent, require_existing=True)
        lock = os.open(UNIT.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "install":
                install(args.user, args.enable_kernel_control, False, args.mac)
            else:
                remove(False)
        finally:
            os.close(lock)
        return 0
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
