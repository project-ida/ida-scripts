#!/usr/bin/env python3
r"""Collect and upload one computer health measurement, then exit.

Records CPU utilisation (sampled over one second), RAM, swap, disk space
and system boot time in the existing computer_health PostgreSQL table.
When a local AnyDesk ID is available, updates the computers table in a
separate transaction after saving the health measurement. Windows discovers
AnyDesk from its service or a running client, with PATH as a fallback.
On Linux, the anydesk command is located on PATH.

Setup (from the ida-scripts directory):
    python3 -m pip install psutil psycopg2-binary

Place a psql_credentials.py file beside this script, containing PGHOST,
PGPORT, PGDATABASE, PGUSER and PGPASSWORD. Never commit credentials.
For AnyDesk reporting, the database role needs the INSERT, UPDATE and SELECT
privileges used by the upsert on computers.

Set the computer name if not already configured:
    python3 set_env.py

Enter COMPUTER_NAME as the variable name and the assigned computer name
as its value. Open a new terminal before testing. On Linux/macOS,
set_env.py also adds the variable to the user's crontab. Use the same
user account for configuration and scheduling.

Usage:
    python3 monitor_computer_health.py --dry-run
    python3 monitor_computer_health.py

Options:
    --dry-run       Read-only. Print measurements and the detected AnyDesk ID.
    --quiet, -q     Suppress successful upload messages (errors still printed).
    --path PATH     Monitor a different filesystem. Defaults to the filesystem
                    containing this script.
    --no-restart-anydesk
                    Skip service recovery after a failed AnyDesk ID lookup.
    --no-restart-wifi
                    Disable automatic Wi-Fi cycling.
    --wifi-adapter ADAPTER
                    Override the automatic adapter with a Windows adapter
                    name or macOS Wi-Fi device.

Create the scheduled task with python3 tasks.py add on Linux/macOS.
On Windows, run python3 tasks.py add.

Example Linux prompts:
    Task name: computer_health
    Command to run: /usr/bin/python3 /home/username/ida-scripts/monitor_computer_health.py --quiet
    Run how often? (5m, 2h, 1d, 1w): 1m

Example Windows prompts:
    Task name: computer_health
    Command to run: pythonw "C:\Users\username\ida-scripts\monitor_computer_health.py" --quiet
    Run how often? (5m, 2h, 1d, 1w): 1m

Adjust the script path to match your checkout. Use the Python installation
with the required dependencies. On Linux/macOS, specify the absolute path
to its interpreter. On Windows, pythonw runs the monitor without a console
window.

To locate pythonw.exe, run this in PowerShell as the scheduled account.
    Get-Command pythonw.exe -All | Select-Object -ExpandProperty Source

Choose the executable from the Python installation with the required
dependencies. If the task has trouble finding that executable, use its full
path in the Program/script field in Task Scheduler.

On Linux, optionally prefix the scheduled command with
/usr/bin/flock -n /tmp/ida-computer-health-$USER.lock
to prevent overlapping runs.

Internet monitoring and Wi-Fi recovery

Keep the computer_health task at 1m. The script checks internet access every
five minutes using Google and Cloudflare HTTPS probes. Either probe can pass.
It confirms a failed check on the next tick, regardless of PostgreSQL
availability. Each invocation attempts the health upload before any Wi-Fi
cycle. A local lock and a persistent 15-minute cooldown guard Wi-Fi cycles.
The two HTTPS probes have up to eight seconds in total, and the upload has
up to twelve seconds before a Wi-Fi cycle. Each Wi-Fi command gets five
seconds, with a two-second hold between disabling and enabling. The next
tick verifies connectivity. If enabling failed, the next tick can report
the AnyDesk ID and retries enabling Wi-Fi before verifying connectivity
on a later tick.

Wi-Fi recovery is enabled by default. Windows and macOS use the Wi-Fi adapter
when discovery finds exactly one. Discovery runs only when a reset is due
and gets up to five seconds. To opt out or select a specific adapter, edit
the existing task with tasks.py edit for cron or change its action in Windows
Task Scheduler. An enable retry can finish a cycle already started.

    Any platform   --no-restart-wifi
    macOS override --wifi-adapter en0
    Windows override --wifi-adapter "Wi-Fi 2"

Wi-Fi permissions for Linux cron

Linux uses NetworkManager. Log in as the user who runs the cron task and
run these commands to check the username, task, and Wi-Fi permission.

    id -un
    crontab -l | grep -F monitor_computer_health.py
    nmcli general permissions | grep -F org.freedesktop.NetworkManager.enable-disable-wifi

If the permission line ends in yes, start with the existing permissions.
If it ends in auth or no, add the one-time permission rule below. Use the
same rule if your terminal reports yes and a scheduled reset logs an
authorization error. Check the log under the cron user's account.

    tail -n 30 ~/.local/state/ida-scripts/computer_health.log

If the grant is needed, open this file as an administrator.

    sudoedit /etc/polkit-1/rules.d/49-ida-wifi.rules

Add the rule below and replace YOUR_CRON_USER with the login name shown by
id -un. Save it and rerun the permission check as that user.

    polkit.addRule(function(action, subject) {
        if (action.id === "org.freedesktop.NetworkManager.enable-disable-wifi" &&
            subject.user === "YOUR_CRON_USER") {
            return polkit.Result.YES;
        }
    });

This grants the Wi-Fi toggle to that user. The separate sudo rule below
covers restarting the AnyDesk service.

Wi-Fi permissions for macOS

Find the Wi-Fi device with /usr/sbin/networksetup -listallhardwareports.
Use an account that can run networksetup -setairportpower without a prompt.

Wi-Fi permissions for Windows Task Scheduler

Wi-Fi reset needs an administrator account with Run with highest privileges
selected for computer_health. If you already set up that task this way for
AnyDesk, the existing elevation covers Wi-Fi resets too. To verify or set
it, follow the Windows AnyDesk permission steps below.

Find the adapter name with netsh interface show interface. In the task's
Conditions tab, allow it to start when the network is unavailable.

Recovery events, including elapsed time, go to computer_health.log in
%LOCALAPPDATA%\ida-scripts on Windows or ~/.local/state/ida-scripts elsewhere.
Read the log under the task's account, including when the task uses pythonw.

AnyDesk recovery

On Linux with systemd and on Windows, a failed AnyDesk ID lookup after a
successful health upload can trigger a service restart and a second lookup.
AnyDesk uses its own 10-minute cooldown. Service restarts wait through Wi-Fi
recovery and verification. Uploads with AnyDesk work have a 30-second budget.
The service restart gets up to 12 seconds and can disconnect active sessions.
Dry runs and --no-restart-anydesk skip service recovery.

AnyDesk restart permissions for Linux cron

Open the sudoers drop-in as an administrator.
    sudo visudo -f /etc/sudoers.d/ida-anydesk

Add this rule using the name of the account that owns the cron job and the
path to systemctl on that machine.
    username ALL=(root) NOPASSWD: /usr/bin/systemctl restart anydesk.service

If needed, run id -un as the cron user to check the name and run
command -v systemctl to check the path. The monitor runs under the cron
account and uses sudo -n for just the AnyDesk restart.

AnyDesk restart permissions for Windows Task Scheduler

From normal PowerShell as the scheduled account, check membership in the
local Administrators group.
    whoami /groups | Select-String -SimpleMatch 'S-1-5-32-544'

Group used for deny only means the account is a member and this window uses
limited privileges. If the account is a member, open Administrator PowerShell
and approve the Windows prompt.
    Start-Process powershell.exe -Verb RunAs

In the Administrator window, open Task Scheduler.
    taskschd.msc

In Task Scheduler Library, open computer_health Properties and select General.
Keep Run only when user is logged on selected for the interactive task. Check
Run with highest privileges and click OK. Verify the new run level.
    (Get-ScheduledTask -TaskName 'computer_health').Principal | Format-List UserId, RunLevel, LogonType

Expect RunLevel Highest and LogonType Interactive for this setup. A standard
account needs service-specific start and stop permissions. A portable client
can report its ID through the running process or PATH.

Manage the task with these commands. Use python on Windows.
    python3 tasks.py list
    python3 tasks.py edit
    python3 tasks.py remove

The script exits with a nonzero status if COMPUTER_NAME is missing or an
upload of the health measurement fails. Failed measurements are not buffered
or retried.
"""

import argparse
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import errno
from http import HTTPStatus
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Optional

import psutil

SCRIPT_PATH = Path(__file__).resolve()
SCRIPT_DIR = SCRIPT_PATH.parent
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ANYDESK_SERVICE = "anydesk.service"
ANYDESK_RESTART_COOLDOWN_SECONDS = 10 * 60
ANYDESK_RESTART_TIMEOUT = 12
ANYDESK_RESTART_RESERVE = ANYDESK_RESTART_TIMEOUT + 7  # Service checks and exit time.
INTERNET_CHECK_MINUTES = 5
HTTPS_PROBE_TIMEOUT = 4
PROBE_HOSTS = ("connectivitycheck.gstatic.com", "cp.cloudflare.com")
HTTPS_PROBE_FAILED = 3
WIFI_COOLDOWN_SECONDS = 15 * 60
WIFI_COMMAND_TIMEOUT = 5
WIFI_OFF_SECONDS = 2
HEALTH_UPLOAD_TIMEOUT = 12
UPLOAD_WITH_ANYDESK_TIMEOUT = 30
HEALTH_SAVED = "Health measurement committed"

INSERT_SQL = """
INSERT INTO computer_health (
    time, computer_name, cpu_percent,
    memory_total_bytes, memory_available_bytes,
    swap_total_bytes, swap_used_bytes,
    disk_total_bytes, disk_free_bytes, boot_time
) VALUES (
    %(time)s, %(computer_name)s, %(cpu_percent)s,
    %(memory_total_bytes)s, %(memory_available_bytes)s,
    %(swap_total_bytes)s, %(swap_used_bytes)s,
    %(disk_total_bytes)s, %(disk_free_bytes)s, %(boot_time)s
)
"""

UPSERT_ANYDESK_SQL = """
INSERT INTO computers (computer_name, anydesk_address, anydesk_updated_at)
VALUES (%s, %s, now())
ON CONFLICT (computer_name) DO UPDATE SET
    anydesk_address = EXCLUDED.anydesk_address,
    anydesk_updated_at = EXCLUDED.anydesk_updated_at
WHERE computers.anydesk_updated_at IS NULL
   OR computers.anydesk_updated_at < EXCLUDED.anydesk_updated_at
"""


def collect_metrics(computer_name, disk_path):
    # A blocking one-second sample works even in a fresh cron process.
    cpu_percent = psutil.cpu_percent(interval=1.0)
    memory = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage(str(disk_path))

    return {
        "time": datetime.now(timezone.utc),
        "computer_name": computer_name,
        "cpu_percent": cpu_percent,
        "memory_total_bytes": memory.total,
        "memory_available_bytes": memory.available,
        "swap_total_bytes": swap.total,
        "swap_used_bytes": swap.used,
        "disk_total_bytes": disk.total,
        "disk_free_bytes": disk.free,
        "boot_time": datetime.fromtimestamp(
            psutil.boot_time(), timezone.utc
        ).replace(microsecond=0),
    }


def local_state_directory():
    if sys.platform == "win32":
        state_home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_home = Path.home() / ".local" / "state"
    return state_home / "ida-scripts"


def log_event(computer_name, message):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = f"{timestamp} | {computer_name} | {message}"
    try:
        log_path = local_state_directory() / "computer_health.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log:
            log.write(line + "\n")
    except (OSError, RuntimeError) as exc:
        line += f"\n{computer_name}: recovery log write failed ({exc})."
    if sys.stderr is not None:
        try:
            print(line, file=sys.stderr)
        except (OSError, UnicodeError):
            pass


def run_worker(arguments, timeout, *, input_data=None):
    executable = Path(sys.executable)
    if executable.name.casefold() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    # The process deadline also bounds DNS and other blocking library calls.
    return subprocess.run(
        [str(executable), "-X", "utf8", str(SCRIPT_PATH), *arguments],
        stdin=subprocess.DEVNULL if input_data is None else None,
        input=input_data, capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=NO_CONSOLE,
    )


def probe_https(host):
    try:
        with closing(HTTPSConnection(host, timeout=3)) as connection:
            connection.request("GET", "/generate_204")
            with connection.getresponse() as response:
                if response.status == HTTPStatus.NO_CONTENT:
                    return 0
                print(f"HTTP {response.status}", file=sys.stderr)
    except (OSError, HTTPException) as exc:
        print(exc, file=sys.stderr)
    return HTTPS_PROBE_FAILED


def internet_check_error():
    failures = []
    for host in PROBE_HOSTS:
        try:
            result = run_worker(["--probe-https", host], HTTPS_PROBE_TIMEOUT)
        except subprocess.TimeoutExpired:
            failures.append(f"{host} timed out")
            continue
        if result.returncode == 0:
            return None
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        if result.returncode != HTTPS_PROBE_FAILED:
            raise RuntimeError(f"HTTPS probe worker failed ({detail})")
        failures.append(f"{host} ({detail})")
    return ", ".join(failures)


def windows_powershell():
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    return str(system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def find_wifi_adapter():
    if sys.platform.startswith("linux"):
        if shutil.which("nmcli") is None:
            raise RuntimeError("NetworkManager's nmcli was not found")
        return ""
    if sys.platform == "win32":
        # Match the numeric IEEE 802.11 interface type or wireless LAN media.
        command = [
            windows_powershell(), "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "Get-NetAdapter -Physical -ErrorAction Stop | "
            "Where-Object { $_.InterfaceType -eq 71 -or $_.NdisPhysicalMedium -in 1, 9 } | "
            "Select-Object -ExpandProperty Name",
        ]
    elif sys.platform == "darwin":
        command = ["/usr/sbin/networksetup", "-listallhardwareports"]
    else:
        raise RuntimeError("Wi-Fi recovery is available on Linux, macOS and Windows")

    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        encoding="utf-8-sig", errors="replace", timeout=WIFI_COMMAND_TIMEOUT, creationflags=NO_CONSOLE,
    )
    if sys.platform == "darwin":
        adapters = re.findall(r"^Hardware Port: (?:Wi-Fi|AirPort)\nDevice: (\S+)", result.stdout, re.MULTILINE)
    else:
        adapters = [name.strip() for name in result.stdout.splitlines() if name.strip()]
    if len(adapters) == 1:
        return adapters[0]
    if adapters:
        raise RuntimeError(f"Multiple Wi-Fi adapters found ({', '.join(adapters)}). Select one with --wifi-adapter.")
    raise RuntimeError("No Wi-Fi adapter found")


def wifi_reset_commands(adapter):
    if sys.platform == "win32" and adapter:
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        netsh = system_root / "System32" / "netsh.exe"
        command = [str(netsh), "interface", "set", "interface", f"name={adapter}"]
        return [*command, "admin=disabled"], [*command, "admin=enabled"]
    if sys.platform == "darwin" and adapter:
        command = ["/usr/sbin/networksetup", "-setairportpower", adapter]
    elif sys.platform.startswith("linux") and adapter == "":
        command = ["nmcli", "radio", "wifi"]
    else:
        raise ValueError("--wifi-adapter is available on Windows and macOS")
    return [*command, "off"], [*command, "on"]


@dataclass
class WifiState:
    next_routine_minute: int = 0
    followup_minute: Optional[int] = None
    verify_pending: bool = False
    last_attempt: float = 0.0
    pending_adapter: Optional[str] = None


def read_wifi_state(path):
    try:
        return WifiState(**json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return WifiState()


def save_wifi_state(path, state):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(asdict(state), handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def due_wifi_recovery(path, state, minute, adapter, computer_name):
    if state.followup_minute is not None and minute < state.followup_minute:
        return None
    if state.pending_adapter is not None:
        return "enable"
    routine_due = minute >= state.next_routine_minute
    if not routine_due and state.followup_minute is None:
        return None

    error = internet_check_error()
    if routine_due:
        state.next_routine_minute = minute + INTERNET_CHECK_MINUTES
    action = None
    state.followup_minute = None
    if state.verify_pending:
        if error is None:
            log_event(computer_name, "Internet connectivity verified after Wi-Fi recovery.")
        else:
            log_event(computer_name, f"Internet still unreachable after Wi-Fi recovery ({error}).")
        state.verify_pending = False
    elif error is not None:
        log_event(computer_name, f"Internet check failed ({error}).")
        if routine_due:
            state.followup_minute = minute + 1
        elif adapter is not None:
            if time.time() - state.last_attempt >= WIFI_COOLDOWN_SECONDS:
                action = "cycle"
            else:
                log_event(computer_name, "Wi-Fi recovery is on cooldown.")
    save_wifi_state(path, state)
    return action


def run_wifi_command(command, operation, computer_name):
    try:
        subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, check=True,
            text=True, errors="replace", timeout=WIFI_COMMAND_TIMEOUT,
            creationflags=NO_CONSOLE,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            detail = (exc.stderr or exc.stdout or "").strip() or detail
        log_event(computer_name, f"Wi-Fi {operation} failed ({detail}).")
        return False
    return True


def recover_wifi(path, state, minute, adapter, computer_name, action):
    cycling = action == "cycle"
    target = adapter if cycling else state.pending_adapter
    disable, enable = wifi_reset_commands(target)
    if cycling:
        state.last_attempt = time.time()
        state.pending_adapter = target
    state.followup_minute = minute + 1
    state.verify_pending = True
    save_wifi_state(path, state)

    target_name = target or "NetworkManager Wi-Fi radio"
    message = "Cycling Wi-Fi" if cycling else "Retrying Wi-Fi enable"
    log_event(computer_name, f"{message} for {target_name}.")
    started = time.monotonic()
    try:
        if cycling and run_wifi_command(disable, "disable", computer_name):
            time.sleep(WIFI_OFF_SECONDS)
    finally:
        # The disable command may have changed the adapter before failing.
        enabled = run_wifi_command(enable, "enable", computer_name)
    if enabled:
        state.pending_adapter = None
        save_wifi_state(path, state)
    outcome = "verification due next tick" if enabled else "enable retry due next tick"
    elapsed = time.monotonic() - started
    log_event(computer_name, f"Wi-Fi recovery commands finished in {elapsed:.1f}s ({outcome}).")


def find_windows_anydesk():
    try:
        services = [
            service
            for service in psutil.win_service_iter()
            if service.name().casefold().startswith("anydesk")
        ]
    except (OSError, psutil.Error):
        services = []

    for service in sorted(services, key=lambda service: service.name().casefold()):
        try:
            command = os.path.expandvars(service.binpath())
            # The service command can include a quoted path and arguments.
            match = re.match(
                r'\s*(?:"([^"]+\.exe)"|([^"]+?\.exe))(?=\s|$)',
                command,
                re.IGNORECASE,
            )
            if not match:
                continue
            executable = Path(match[1] or match[2])
            if executable.is_absolute() and executable.is_file():
                return str(executable), service
        except (OSError, psutil.Error):
            continue

    try:
        for process in psutil.process_iter(["name", "exe"]):
            name = (process.info["name"] or "").casefold()
            if name == "anydesk.exe" and process.info["exe"]:
                return process.info["exe"], None
    except (OSError, psutil.Error):
        pass

    return shutil.which("AnyDesk.exe"), None


def lookup_anydesk_address(executable, computer_name, *, report_invalid=False):
    try:
        result = subprocess.run(
            [executable, "--get-id"], stdin=subprocess.DEVNULL,
            capture_output=True, check=True,
            encoding="ascii", errors="replace", timeout=5,
            creationflags=NO_CONSOLE,
        )
    except subprocess.SubprocessError as exc:
        print(f"{computer_name}: AnyDesk lookup failed: {exc}", file=sys.stderr)
        return None

    address = result.stdout.strip().replace(" ", "")
    if re.fullmatch(r"[0-9]{9,10}", address):
        return address
    if report_invalid:
        print(f"{computer_name}: AnyDesk lookup returned no valid ID", file=sys.stderr)
    return None


def linux_anydesk_restart_command():
    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise RuntimeError("systemctl is unavailable")
    unit = subprocess.run(
        [systemctl, "show", "-p", "LoadState", "--value", ANYDESK_SERVICE],
        stdin=subprocess.DEVNULL, capture_output=True, check=True,
        text=True, errors="replace", timeout=5,
    )
    load_state = unit.stdout.strip()
    if load_state != "loaded":
        raise RuntimeError(f"{ANYDESK_SERVICE} load state is {load_state or 'unknown'}")

    command = [systemctl, "restart", ANYDESK_SERVICE]
    if os.geteuid() != 0:
        command = ["sudo", "-n", "--", *command]
    return command


def check_windows_service_restart_access(service_name):
    import ctypes
    from ctypes import wintypes

    # Request both rights on the same handle before asking PowerShell to stop the service.
    SC_MANAGER_CONNECT = 0x0001
    SERVICE_START = 0x0010
    SERVICE_STOP = 0x0020
    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    api.OpenSCManagerW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    api.OpenSCManagerW.restype = wintypes.HANDLE
    api.OpenServiceW.argtypes = (wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD)
    api.OpenServiceW.restype = wintypes.HANDLE
    api.CloseServiceHandle.argtypes = (wintypes.HANDLE,)
    api.CloseServiceHandle.restype = wintypes.BOOL

    manager = api.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not manager:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        service = api.OpenServiceW(manager, service_name, SERVICE_START | SERVICE_STOP)
        if not service:
            raise ctypes.WinError(ctypes.get_last_error())
        api.CloseServiceHandle(service)
    finally:
        api.CloseServiceHandle(manager)


def windows_anydesk_restart_command(service, service_name):
    if service.start_type() == "disabled":
        raise RuntimeError(f"{service_name} has a disabled startup type")
    check_windows_service_restart_access(service_name)

    environment = os.environ.copy()
    environment["IDA_ANYDESK_SERVICE"] = service_name
    command = [
        windows_powershell(), "-NoProfile", "-NonInteractive", "-Command",
        "Get-Service -Name ([System.Management.Automation.WildcardPattern]::Escape($env:IDA_ANYDESK_SERVICE)) "
        "-ErrorAction Stop | "
        "Restart-Service -ErrorAction Stop -Confirm:$false",
    ]
    return command, environment


def lock_restart_attempt(attempt):
    try:
        if sys.platform == "win32":
            import msvcrt

            attempt.seek(0)
            msvcrt.locking(attempt.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(attempt, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def restart_anydesk_service(computer_name, windows_service):
    try:
        attempt_path = local_state_directory() / "anydesk-restart"
        attempt_path.parent.mkdir(parents=True, exist_ok=True)
        with attempt_path.open("a", encoding="ascii") as attempt:
            if not lock_restart_attempt(attempt):
                return False

            # A nonempty file's modification time records the last attempt.
            state = os.fstat(attempt.fileno())
            elapsed = time.time() - state.st_mtime
            if state.st_size and 0 <= elapsed < ANYDESK_RESTART_COOLDOWN_SECONDS:
                return False

            # Record the attempt first so timeouts and failures also respect the cooldown.
            attempt.truncate(0)
            attempt.write(datetime.now(timezone.utc).isoformat() + "\n")
            attempt.flush()

            if windows_service is not None:
                service_name = windows_service.name()
                command, environment = windows_anydesk_restart_command(windows_service, service_name)
            else:
                service_name = ANYDESK_SERVICE
                command = linux_anydesk_restart_command()
                environment = None
            log_event(computer_name, f"Restarting {service_name} after a failed AnyDesk ID lookup.")
            subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, check=True,
                text=True, errors="replace", env=environment,
                timeout=ANYDESK_RESTART_TIMEOUT, creationflags=NO_CONSOLE,
            )
    except (OSError, RuntimeError, psutil.Error, subprocess.SubprocessError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            detail = exc.stderr.strip() or detail
        log_event(computer_name, f"AnyDesk restart failed ({detail}).")
        return False
    return True


def read_anydesk_address(computer_name, *, restart_on_failure=False, restart_before=None):
    try:
        windows_service = None
        if sys.platform == "win32":
            executable, windows_service = find_windows_anydesk()
        else:
            executable = shutil.which("anydesk")
        if not executable:
            return None

        recovery_enabled = restart_on_failure and (
            sys.platform.startswith("linux") or windows_service is not None
        )
        address = lookup_anydesk_address(executable, computer_name, report_invalid=recovery_enabled)
        time_for_restart = restart_before is None or time.monotonic() < restart_before
        if (address is None and recovery_enabled and time_for_restart
                and restart_anydesk_service(computer_name, windows_service)):
            address = lookup_anydesk_address(executable, computer_name, report_invalid=True)
            if address is not None:
                log_event(computer_name, "AnyDesk ID lookup recovered after restart.")
        return address
    except (OSError, psutil.Error) as exc:
        print(f"{computer_name}: AnyDesk lookup failed: {exc}", file=sys.stderr)
        return None


def insert_metrics(metrics, *, restart_anydesk_on_failure=True, health_only=False, restart_before=None):
    # Import only for real uploads; dry runs need neither credentials nor a driver.
    import psycopg2

    try:
        from psql_credentials import PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD
    except ImportError as exc:
        raise RuntimeError(
            "Copy a valid psql_credentials.py into ida-scripts with "
            "PGHOST, PGPORT, PGDATABASE, PGUSER and PGPASSWORD."
        ) from exc

    # One health upload attempt per invocation. The next scheduled invocation
    # collects a fresh measurement if this upload fails.
    with closing(psycopg2.connect(
        host=PGHOST,
        port=PGPORT,
        dbname=PGDATABASE,
        user=PGUSER,
        password=PGPASSWORD,
        connect_timeout=5,
        options="-c statement_timeout=5000",
    )) as connection:
        with connection:  # Commit on success, roll back on error.
            with connection.cursor() as cursor:
                cursor.execute(INSERT_SQL, metrics)

        # Report the commit immediately so a timeout in optional work keeps the sample's status.
        print(HEALTH_SAVED, flush=True)
        if health_only:
            return
        computer_name = metrics["computer_name"]
        address = read_anydesk_address(
            computer_name, restart_on_failure=restart_anydesk_on_failure, restart_before=restart_before,
        )
        if address is None:
            return

        try:
            with connection:
                with connection.cursor() as cursor:
                    cursor.execute(UPSERT_ANYDESK_SQL, (computer_name, address))
        except psycopg2.Error as exc:
            print(f"{computer_name}: AnyDesk update failed: {exc}", file=sys.stderr)


def upload_metrics_worker(mode, restart_before):
    try:
        metrics = json.load(sys.stdin)
        for field in ("time", "boot_time"):
            metrics[field] = datetime.fromisoformat(metrics[field])
        insert_metrics(
            metrics, restart_anydesk_on_failure=mode == "restart-anydesk",
            health_only=mode == "health-only", restart_before=restart_before,
        )
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def upload_metrics(metrics, *, health_only, restart_anydesk_on_failure):
    computer_name = metrics["computer_name"]
    if health_only:
        timeout = HEALTH_UPLOAD_TIMEOUT
        mode = "health-only"
    else:
        timeout = UPLOAD_WITH_ANYDESK_TIMEOUT
        mode = "restart-anydesk" if restart_anydesk_on_failure else "lookup-anydesk"
    restart_before = time.monotonic() + timeout - ANYDESK_RESTART_RESERVE
    try:
        result = run_worker(
            ["--upload-metrics", mode, str(restart_before)], timeout,
            input_data=json.dumps(metrics, default=lambda value: value.isoformat()),
        )
    except subprocess.TimeoutExpired as exc:
        uploaded = HEALTH_SAVED.encode("ascii") in (exc.stdout or b"").splitlines()
        message = "AnyDesk work timed out after health upload" if uploaded else "Health upload timed out"
        log_event(computer_name, f"{message} after {timeout}s.")
        return uploaded
    except OSError as exc:
        log_event(computer_name, f"Health upload could not start ({exc}).")
        return False

    uploaded = HEALTH_SAVED in result.stdout.splitlines()
    if result.returncode or not uploaded:
        detail = result.stderr.strip() or f"worker exit status {result.returncode}"
        message = "AnyDesk work failed after health upload" if uploaded else "Health upload failed"
        log_event(computer_name, f"{message} ({detail}).")
    elif result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)
    return uploaded


def upload_with_wifi_checks(metrics, adapter, restart_anydesk_on_failure, minute, started):
    computer_name = metrics["computer_name"]
    action = None
    reconnecting = False
    with ExitStack() as stack:
        try:
            directory = local_state_directory()
            directory.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context((directory / "wifi.lock").open("a+b"))
            if lock_restart_attempt(lock):
                state_path = directory / "wifi-state.json"
                state = read_wifi_state(state_path)
                reconnecting = state.verify_pending or state.pending_adapter is not None
                action = due_wifi_recovery(state_path, state, minute, adapter, computer_name)
                if action == "cycle" and adapter == "":
                    adapter = find_wifi_adapter()
            else:
                # Another invocation may be cycling Wi-Fi. Keep this invocation's health sample.
                reconnecting = True
        except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            action = None
            log_event(computer_name, f"Internet monitoring failed ({exc}).")

        try:
            # An enable retry can persist across many ticks. Keep the ID lookup eligible.
            return upload_metrics(
                metrics, health_only=action == "cycle",
                restart_anydesk_on_failure=restart_anydesk_on_failure and not reconnecting and action is None,
            )
        finally:
            if action is not None:
                try:
                    recover_wifi(state_path, state, minute, adapter, computer_name, action)
                except (OSError, RuntimeError, ValueError) as exc:
                    log_event(computer_name, f"Wi-Fi recovery failed ({exc}).")
                elapsed = time.monotonic() - started
                log_event(computer_name, f"Health monitor finished the recovery tick in {elapsed:.1f}s.")


def main(argv=None):
    started = time.monotonic()
    minute = int(time.time()) // 60
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--probe-https" and argv[1] in PROBE_HOSTS:
        return probe_https(argv[1])
    if len(argv) == 3 and argv[0] == "--upload-metrics":
        return upload_metrics_worker(argv[1], float(argv[2]))

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--path", type=Path, default=SCRIPT_DIR,
        help="Path on the filesystem to monitor (default: script directory)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the measurements and AnyDesk ID without connecting to PostgreSQL",
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true",
        help="Suppress success messages; errors still go to stderr",
    )
    parser.add_argument(
        "--no-restart-anydesk", dest="restart_anydesk_on_failure", action="store_false",
        help="Skip service recovery after a failed AnyDesk ID lookup",
    )
    wifi_options = parser.add_mutually_exclusive_group()
    wifi_options.add_argument(
        "--wifi-adapter", metavar="ADAPTER",
        help="Override the automatic Wi-Fi adapter on Windows or macOS",
    )
    wifi_options.add_argument(
        "--no-restart-wifi", dest="wifi_adapter", action="store_const", const=None,
        help="Disable automatic Wi-Fi cycling (enabled by default)",
    )
    # Accept the old flag so scheduled commands using it still start.
    wifi_options.add_argument(
        "--restart-wifi", dest="wifi_adapter", nargs="?", const="", help=argparse.SUPPRESS,
    )
    parser.set_defaults(wifi_adapter="")
    # Accept the old flag so scheduled commands using it still start.
    parser.add_argument(
        "--restart-anydesk-on-failure", dest="restart_anydesk_on_failure", action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if args.wifi_adapter:
        try:
            wifi_reset_commands(args.wifi_adapter)
        except ValueError as exc:
            parser.error(str(exc))

    computer_name = os.getenv("COMPUTER_NAME", "").strip()
    if not computer_name:
        print("ERROR: COMPUTER_NAME environment variable not set.", file=sys.stderr)
        print(f'Run: "{sys.executable}" "{SCRIPT_DIR / "set_env.py"}"', file=sys.stderr)
        print("Enter COMPUTER_NAME as the variable name and the assigned IDA "
              "computer name as its value. Open a new terminal before retrying.",
              file=sys.stderr)
        return 1

    try:
        disk_path = args.path.expanduser().resolve(strict=True)
        metrics = collect_metrics(computer_name, disk_path)
        if args.dry_run:
            metrics["anydesk_address"] = read_anydesk_address(computer_name)
            print(json.dumps(metrics, default=lambda dt: dt.isoformat(), indent=2))
        else:
            if not upload_with_wifi_checks(
                metrics, args.wifi_adapter, args.restart_anydesk_on_failure, minute, started,
            ):
                return 1
            if not args.quiet:
                print(f"{metrics['time'].isoformat()} | {computer_name}: health measurement uploaded")
        return 0
    except Exception as exc:
        print(f"{computer_name}: health monitoring failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
