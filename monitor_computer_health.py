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
    --dry-run       Print measurements and the detected AnyDesk ID.
    --quiet, -q     Suppress successful upload messages (errors still printed).
    --path PATH     Monitor a different filesystem. Defaults to the filesystem
                    containing this script.
    --no-restart-anydesk
                    Skip service recovery after a failed AnyDesk ID lookup.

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

On Linux with systemd and on Windows, the normal upload retries a failed Anydesk ID
lookup once after restarting the installed AnyDesk service. A restart can
disconnect active sessions. The monitor limits recovery attempts to one per
10 minutes per user. Dry runs and --no-restart-anydesk skip recovery.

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
from contextlib import closing
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import psutil

SCRIPT_DIR = Path(__file__).resolve().parent
ANYDESK_SERVICE = "anydesk.service"
ANYDESK_RESTART_COOLDOWN_SECONDS = 10 * 60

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
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        result = subprocess.run(
            [executable, "--get-id"], stdin=subprocess.DEVNULL,
            capture_output=True, check=True,
            encoding="ascii", errors="replace", timeout=5,
            creationflags=creationflags,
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

    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    environment = os.environ.copy()
    environment["IDA_ANYDESK_SERVICE"] = service_name
    command = [
        str(powershell), "-NoProfile", "-NonInteractive", "-Command",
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
        if windows_service is not None:
            state_home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        else:
            state_home = Path.home() / ".local" / "state"
        attempt_path = state_home / "ida-scripts" / "anydesk-restart"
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
                run_options = {
                    "env": environment, "creationflags": subprocess.CREATE_NO_WINDOW, "timeout": 60,
                }
            else:
                service_name = ANYDESK_SERVICE
                command = linux_anydesk_restart_command()
                run_options = {"timeout": 30}
            print(f"{computer_name}: Restarting {service_name} after a failed ID lookup", file=sys.stderr)
            subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, check=True,
                text=True, errors="replace", **run_options,
            )
    except (OSError, RuntimeError, psutil.Error, subprocess.SubprocessError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            detail = exc.stderr.strip() or detail
        print(f"{computer_name}: AnyDesk restart failed: {detail}", file=sys.stderr)
        return False
    return True


def read_anydesk_address(computer_name, *, restart_on_failure=False):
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
        if address is None and recovery_enabled and restart_anydesk_service(computer_name, windows_service):
            address = lookup_anydesk_address(executable, computer_name, report_invalid=True)
            if address is not None:
                print(f"{computer_name}: AnyDesk ID lookup recovered after restart", file=sys.stderr)
        return address
    except (OSError, psutil.Error) as exc:
        print(f"{computer_name}: AnyDesk lookup failed: {exc}", file=sys.stderr)
        return None


def insert_metrics(metrics, *, restart_anydesk_on_failure=True):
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

        computer_name = metrics["computer_name"]
        address = read_anydesk_address(computer_name, restart_on_failure=restart_anydesk_on_failure)
        if address is None:
            return

        try:
            with connection:
                with connection.cursor() as cursor:
                    cursor.execute(UPSERT_ANYDESK_SQL, (computer_name, address))
        except psycopg2.Error as exc:
            print(f"{computer_name}: AnyDesk update failed: {exc}", file=sys.stderr)


def main(argv=None):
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
    # Accept the old flag so scheduled commands using it still start.
    parser.add_argument(
        "--restart-anydesk-on-failure", dest="restart_anydesk_on_failure", action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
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
            insert_metrics(metrics, restart_anydesk_on_failure=args.restart_anydesk_on_failure)
            if not args.quiet:
                print(f"{metrics['time'].isoformat()} | {computer_name}: health measurement uploaded")
        return 0
    except Exception as exc:
        print(f"{computer_name}: health monitoring failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
