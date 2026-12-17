#!/usr/bin/env python3
r"""Collect and upload one computer health measurement, then exit.

Records CPU, RAM, swap, disk space, and boot time in computer_health.
Reports the local IPv4 address, username, and AnyDesk ID in computers when available.

Install dependencies for the Python interpreter that will run the task.
For system Python on Raspberry Pi OS or Debian, use the distro packages.

    sudo apt install python3-psutil python3-psycopg2

On Windows or in an activated virtual environment, use pip.

    python -m pip install psutil psycopg2-binary

Place a psql_credentials.py file beside this script, containing PGHOST,
PGPORT, PGDATABASE, PGUSER and PGPASSWORD. Never commit credentials.
For reporting computer details, the database role needs the INSERT, UPDATE
and SELECT privileges used by the upserts on computers.

From the ida-scripts directory, set the computer name if needed.

    python3 set_env.py

On Windows, run python set_env.py. Enter COMPUTER_NAME as the variable name
and the assigned computer name as its value. Open a new terminal before
testing. On Linux/macOS, set_env.py also adds the variable to the user's
crontab. Use the same user account for configuration and scheduling.

Test the readings with a dry run, then run the monitor once to test the
database upload. Use python for these manual commands on Windows.

    python3 monitor_computer_health.py --dry-run
    python3 monitor_computer_health.py

After scheduling, check that computer_health.time advances and that
computers.ip_address contains the local IPv4 chosen for the route to 1.1.1.1.
If no IPv4 route is available, the last stored address is kept.
The computers.username field records the account running the scheduled task.
For a Windows account named DOMAIN\Lab User, the field stores Lab User.
On hosts reporting AnyDesk, also check computers.anydesk_updated_at.

Options

    --dry-run       Read-only. Print measurements, IPv4, username, and cached AnyDesk ID.
    --quiet, -q     Suppress successful upload messages (errors still printed).
    --path PATH     Monitor a different filesystem. Defaults to the filesystem
                    containing this script.
    --no-restart-anydesk
                    Disable automatic AnyDesk service recovery.
    --no-restart-wifi
                    Disable automatic Wi-Fi cycling.
    --wifi-adapter ADAPTER
                    Override the automatic adapter with a Windows adapter
                    name or macOS Wi-Fi device.

Scheduling

On Linux/macOS, run python3 tasks.py add. Adjust both paths for the
interpreter with the required dependencies and the location of your checkout.

    Task name: computer_health
    Command to run: /usr/bin/python3 /home/username/ida-scripts/monitor_computer_health.py --quiet
    Run how often? (5m, 2h, 1d, 1w): 1m

On Windows, use the full path to pythonw.exe from the Python installation
that passed the upload test. From the ida-scripts folder in PowerShell,
generate the task command with both paths quoted.

    $pythonw = (Get-Item -LiteralPath (Join-Path (Split-Path -Parent (python -c "import sys; print(sys.executable)")) 'pythonw.exe') -ErrorAction Stop).FullName; '"{0}" "{1}" --quiet' -f $pythonw, (Resolve-Path .\monitor_computer_health.py -ErrorAction Stop).Path

Run python tasks.py add as the scheduled account. Name the task
computer_health, paste the generated command at the Command to run prompt,
and set the interval to 1m. pythonw.exe runs the monitor without a console.

Internet monitoring and Wi-Fi recovery

The task checks internet access every five minutes. After two failed checks
it can cycle Wi-Fi. The operating system uses its saved Wi-Fi settings to
reconnect, and the monitor verifies internet access on the next tick.
Add --no-restart-wifi to the task command to disable automatic cycling.

On Raspberry Pi OS and Ubuntu with NetworkManager, list the saved profiles
and their autoconnect settings and priorities.

    nmcli -f NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY connection show

If AUTOCONNECT is no for MIT SECURE, enable it using the profile NAME from
the list.

    sudo nmcli connection modify id "MIT SECURE" connection.autoconnect yes

When several saved NetworkManager profiles are eligible, the one with the
higher autoconnect priority is preferred. Equal priorities favor the most
recently used profile. If both MIT SECURE and MIT GUEST are saved, set their
priorities so the Pi prefers MIT SECURE.

    sudo nmcli connection modify id "MIT SECURE" connection.autoconnect-priority 100
    sudo nmcli connection modify id "MIT GUEST" connection.autoconnect-priority 0

Run the listing command again to confirm the saved priorities.

On Windows, enable Connect automatically for the saved network. On macOS,
enable Auto-Join.

MIT SECURE also needs working credentials that are available when the
machine is unattended. If the Pi still fails to reconnect, check its
NetworkManager journal.

    sudo journalctl -u NetworkManager -b -n 80 --no-pager

Wi-Fi permissions for Linux cron

From the cron user's shell, check whether that account can toggle Wi-Fi
without an interactive login.

    sudo systemd-run --quiet --pipe --collect --uid="$(id -un)" \
        /usr/bin/nmcli general permissions |
        grep -F org.freedesktop.NetworkManager.enable-disable-wifi

If the permission line ends in yes, the account is ready. If it ends in
auth or no, run this one-time command from the cron user's shell to grant
that account the Wi-Fi toggle permission.

    ( wifi_cron_user=$(id -un) && wifi_cron_uid=$(id -u) && wifi_rule_file=$(mktemp) && trap 'rm -f "$wifi_rule_file"' EXIT && python3 -c 'import json, sys; print("polkit.addRule(function(action, subject) { if (action.id === \"org.freedesktop.NetworkManager.enable-disable-wifi\" && subject.user === %s) { return polkit.Result.YES; } });" % json.dumps(sys.argv[1]))' "$wifi_cron_user" > "$wifi_rule_file" && sudo install -C -m 0644 "$wifi_rule_file" "/etc/polkit-1/rules.d/49-ida-wifi-$wifi_cron_uid.rules" )

The installer is quiet on success. Repeat the permission check to confirm yes.

Wi-Fi permissions for macOS

Find the Wi-Fi device with /usr/sbin/networksetup -listallhardwareports.
Use an account that can run networksetup -setairportpower without a prompt.

Recovery log

The monitor writes recovery events and upload worker failures to
computer_health.log under the scheduled account's
%LOCALAPPDATA%\ida-scripts on Windows or ~/.local/state/ida-scripts elsewhere.

AnyDesk checks and recovery

Keep the computer_health task at one minute. On each normal tick the monitor
asks systemd on Linux or the Windows Service Control Manager whether the
installed AnyDesk service is running. If the service stops, the monitor
gives the OS until the next tick to recover it. Local recovery can run
even when the PostgreSQL connection fails.

On all platforms the monitor runs AnyDesk --get-status every 15 minutes.
An online response triggers --get-id when the ID is missing or 24 hours
old. After a stopped service, failed check or restart, the first online
response also triggers --get-id. If that lookup fails, the dashboard
keeps its previous ID and timestamp until a fresh lookup succeeds.

The monitor stores the ID and check schedule in anydesk-state.json beside
computer_health.log. A dry run reads the last known ID, which is null until
the first successful lookup. Only an online response with a valid ID
refreshes computers.anydesk_updated_at. The dashboard shows “Last reported”
after 20 minutes. Test an incoming session to verify access.

An offline, empty or failed status check or a failed ID lookup gets one
retry on the next minute. Two failed checks or a persistently stopped
service can trigger a restart when the latest internet check succeeded
and Wi-Fi has finished reconnecting. Restarts have a ten-minute cooldown.
The next tick checks recovery. A restart can disconnect active sessions.
Use --no-restart-anydesk to disable restarts. macOS and portable Windows
clients can report status without automatic recovery.

Check computer_health.log for lookup, status, restart and database errors.
For a manual online check, run the AnyDesk executable with --get-status.
On macOS the monitor also searches /Applications/AnyDesk.app.

AnyDesk troubleshooting over SSH on Linux

Sign in as the account that runs computer_health. Capture the service state,
AnyDesk processes, and logs before restarting the service or rebooting.

    date -u
    dpkg-query -W anydesk
    systemctl show anydesk.service -p ActiveState -p SubState -p Result \
        -p ExecMainStatus -p Restart -p NRestarts
    df -h /dev/shm
    ps -C anydesk -o user,pid,ppid,etime,args --sort=pid | head -n 20
    grep -Ei 'AnyDesk|Cycling Wi-Fi' "$HOME/.local/state/ida-scripts/computer_health.log" | tail -n 40
    sudo journalctl -u anydesk.service --since '7 days ago' --utc --no-pager
    sudo journalctl --list-boots --utc --no-pager

The service journal query covers all retained boots. To query the client's
current status, run the following as the scheduled account.

    anydesk_status=$(timeout 8s anydesk --get-status </dev/null)
    printf 'AnyDesk status=[%s] exit=%s\n' "$anydesk_status" "$?"

Recover AnyDesk when its queues fill shared memory

If the service exits with 7/BUS or the monitor logs SIGBUS, check whether
/dev/shm is full. On the affected Pi, thousands of ad_qipcq_* files consumed
the space, and AnyDesk tray and frontend processes still held queues open
after the service stopped. Compare the filesystem usage above with the
largest files and their owners.

    sudo du -ahx /dev/shm | sort -hr | head -n 20
    sudo lsof -nP -w /dev/shm | awk 'index($0, "/ad_qipcq_") { if (++count <= 20) print }'

If df shows more usage than du accounts for, look for deleted files that
processes still have open.

    sudo lsof -nP +aL1 /dev/shm | head -n 30

Use the recovery block only when /dev/shm is full and the AnyDesk queue
files account for the buildup. It closes AnyDesk sessions for the current
user, so stay connected over SSH. Run it as the account that owns the
AnyDesk tray and runs computer_health, with administrator sudo access.
If lsof is missing on Pi or Ubuntu, install it with sudo apt install lsof.

Temporarily comment out the computer_health command using crontab -e and
let any running tick finish so a lookup cannot open new queues mid-cleanup.
The block also takes the monitor's existing restart lock. It stops before
removing files if the open-file check fails or any queues are still in use.

    mkdir -p "$HOME/.local/state/ida-scripts"
    (
        flock -w 20 9 || exit 1
        if ! mountpoint -q /dev/shm || ! command -v lsof >/dev/null; then
            printf '%s\n' 'Expected a /dev/shm mount and the lsof command.' >&2
            exit 1
        fi
        sudo systemctl stop anydesk.service || exit 1
        pkill -TERM -u "$(id -u)" -x anydesk || true
        sleep 5

        open_files=$(sudo lsof -nP -w -Q /dev/shm) || exit 1
        if printf '%s\n' "$open_files" |
            awk 'index($0, "/ad_qipcq_") { if (++count <= 8) print }
                 END { exit (count ? 0 : 1) }'
        then
            printf '%s\n' 'AnyDesk queues are still in use. Cleanup stopped.' >&2
            exit 1
        fi

        sudo find /dev/shm -maxdepth 1 -type f -name 'ad_qipcq_*' -delete || exit 1
        df -h /dev/shm
        sudo systemctl start anydesk.service || exit 1
        sleep 3
        systemctl is-active anydesk.service
        timeout 8s anydesk --get-status
    ) 9>>"$HOME/.local/state/ida-scripts/anydesk-restart"

After recovery, try a real incoming AnyDesk connection and restore the
computer_health entry. If cleanup stopped because queues were in use,
inspect the process list before retrying.

Check shared-memory growth without launching AnyDesk

On a Raspberry Pi running AnyDesk 8.1.1, each --get-id and --get-status
call left about 40 KiB of files in /dev/shm. The longer intervals slow
that growth. Existing files can persist across service restarts. The
manual recovery procedure above covers only the older ad_qipcq_* queues.
Compare these counts and allocated sizes over time as the cron user.

    date -u
    df -h /dev/shm
    find /dev/shm -maxdepth 1 -type f -name 'ad_*' -printf '%b %f\n' |
        awk '{ sub(/_[0-9].*/, "", $2); files[$2]++; blocks[$2] += $1 }
             END { for (name in files) printf "%8.2f MiB  %7d files  %s\n", blocks[name]/2048, files[name], name }' |
        sort -nr

AnyDesk restart permissions for Linux cron

From the cron user's shell, paste this whole command to grant passwordless
permission to restart anydesk.service.

    (
        set -e
        anydesk_cron_user=$(id -un)
        anydesk_cron_uid=$(id -u)
        anydesk_systemctl=/usr/bin/systemctl
        if [ ! -x "$anydesk_systemctl" ]; then
            anydesk_systemctl=/bin/systemctl
        fi
        if [ ! -x "$anydesk_systemctl" ]; then
            printf '%s\n' 'Could not find systemctl in /usr/bin or /bin.' >&2
            exit 1
        fi
        case "$anydesk_cron_user" in
            ''|[!a-z_]*|*[!a-zA-Z0-9_.-]*) anydesk_subject="#$anydesk_cron_uid" ;;
            *) anydesk_subject="$anydesk_cron_user" ;;
        esac
        anydesk_rule="/etc/sudoers.d/ida-anydesk-$anydesk_cron_uid"
        anydesk_stage=$(sudo mktemp "$anydesk_rule.XXXXXXXX")
        trap 'if [ -n "$anydesk_stage" ]; then sudo rm -f -- "$anydesk_stage"; fi' EXIT
        printf '%s ALL=(root) NOPASSWD: %s restart anydesk.service\n' \
            "$anydesk_subject" "$anydesk_systemctl" | sudo tee "$anydesk_stage" >/dev/null
        sudo chmod 0440 "$anydesk_stage"
        sudo visudo -c -f "$anydesk_stage"
        sudo mv -fT -- "$anydesk_stage" "$anydesk_rule"
        anydesk_stage=
        printf 'Installed AnyDesk restart permission for %s in %s.\n' "$anydesk_cron_user" "$anydesk_rule"
    )

The installer prints the account and rule path on success. Verify that the
listed restart command has the NOPASSWD tag.

    sudo -l | grep -F 'restart anydesk.service'

Recovery permissions for Windows Task Scheduler

For automatic recovery, schedule the task under an administrator account.
Open Task Scheduler as an administrator. In computer_health Properties,
select Run only when user is logged on and Run with highest privileges.
In Conditions, allow the task to start when the network is unavailable.
Verify the settings in PowerShell.

    (Get-ScheduledTask -TaskName 'computer_health').Principal | Format-List UserId, RunLevel, LogonType

Expect RunLevel Highest and LogonType Interactive.

Manage a cron task with these commands.

    python3 tasks.py list
    python3 tasks.py edit
    python3 tasks.py remove

On Windows, use python tasks.py list or python tasks.py remove. Edit an
existing task in Task Scheduler.

The script exits with a nonzero status if COMPUTER_NAME is missing or an
upload of the health measurement fails. Failed measurements are not buffered
or retried.
"""

import argparse
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import errno
from http import HTTPStatus
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Optional

import psutil

SCRIPT_PATH = Path(__file__).resolve()
SCRIPT_DIR = SCRIPT_PATH.parent
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ANYDESK_SERVICE = "anydesk.service"
MACOS_ANYDESK_EXECUTABLE = Path("/Applications/AnyDesk.app/Contents/MacOS/AnyDesk")
ANYDESK_STATUS_MINUTES = 15
ANYDESK_ID_MINUTES = 24 * 60
ANYDESK_RESTART_COOLDOWN_SECONDS = 10 * 60
ANYDESK_RESTART_TIMEOUT = 12
ANYDESK_RESTART_RESERVE = ANYDESK_RESTART_TIMEOUT + 2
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

UPSERT_IP_ADDRESS_SQL = """
INSERT INTO computers (computer_name, ip_address)
VALUES (%s, %s::inet)
ON CONFLICT (computer_name) DO UPDATE SET
    ip_address = EXCLUDED.ip_address
WHERE computers.ip_address IS DISTINCT FROM EXCLUDED.ip_address
"""

UPSERT_USERNAME_SQL = """
INSERT INTO computers (computer_name, username)
VALUES (%s, %s)
ON CONFLICT (computer_name) DO UPDATE SET
    username = EXCLUDED.username
WHERE computers.username IS DISTINCT FROM EXCLUDED.username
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


def read_primary_ipv4():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # UDP connect selects the local source address without sending a packet.
            sock.connect(("1.1.1.1", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def read_username():
    try:
        if sys.platform == "win32":
            return psutil.Process().username().rsplit("\\", 1)[-1]

        import pwd

        return pwd.getpwuid(os.geteuid()).pw_name
    except (KeyError, OSError, psutil.Error):
        return None


def local_state_directory():
    if sys.platform == "win32":
        state_home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_home = Path.home() / ".local" / "state"
    return state_home / "ida-scripts"


def log_event(computer_name, message, *, persist=True):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = f"{timestamp} | {computer_name} | {message}"
    if persist:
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
    internet_available: bool = False


def read_wifi_state(path):
    try:
        stored_state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return WifiState()
    # The earlier profile-specific recovery also wrote this field.
    if isinstance(stored_state, dict):
        stored_state.pop("profile_activation_attempted", None)
    return WifiState(**stored_state)


def save_state(path, state):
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
    state.internet_available = error is None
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
    save_state(path, state)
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
    save_state(path, state)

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
        save_state(path, state)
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


@dataclass
class AnyDeskState:
    computer_name: str
    address: Optional[str] = None
    next_id_minute: int = 0
    next_probe_minute: int = 0
    followup: Optional[str] = None  # "service", "probe", or "verify" after a restart


def read_anydesk_state(path, computer_name):
    try:
        state = AnyDeskState(**json.loads(path.read_text(encoding="utf-8")))
        if (
            state.computer_name == computer_name
            and isinstance(state.next_id_minute, int)
            and isinstance(state.next_probe_minute, int)
            and (state.address is None or re.fullmatch(r"[0-9]{9,10}", state.address))
        ):
            return state
    except (FileNotFoundError, ValueError, TypeError):
        pass
    return AnyDeskState(computer_name)


def anydesk_service_status(windows_service):
    """Return running, stopped, a transitional state, or None for an unmanaged client."""
    if windows_service is not None:
        if windows_service.start_type() == "disabled":
            return "disabled"
        return windows_service.status()

    if not sys.platform.startswith("linux"):
        return None
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return None
    unit = subprocess.run(
        [systemctl, "show", "--property=LoadState,ActiveState", ANYDESK_SERVICE],
        stdin=subprocess.DEVNULL, capture_output=True, check=True,
        text=True, errors="replace", timeout=3,
    )
    properties = dict(line.split("=", 1) for line in unit.stdout.splitlines() if "=" in line)
    if properties.get("LoadState") == "masked":
        return "disabled"
    if properties.get("LoadState") != "loaded":
        return None
    active = properties.get("ActiveState")
    if active == "active":
        return "running"
    if active in ("inactive", "failed"):
        return "stopped"
    return "pending"


def anydesk_output(executable, option, *, timeout=5, check=True):
    result = subprocess.run(
        [executable, option], stdin=subprocess.DEVNULL, capture_output=True, check=check,
        encoding="ascii", errors="replace", timeout=timeout, creationflags=NO_CONSOLE,
    )
    return result.stdout.strip()


def probe_anydesk(executable, state, minute):
    # Each CLI invocation can leave shared-memory files behind on Linux.
    try:
        status = anydesk_output(executable, "--get-status", timeout=3, check=False).casefold()
    except (OSError, subprocess.SubprocessError) as exc:
        log_event(state.computer_name, f"AnyDesk status check failed ({exc}).")
        return None
    if status != "online":
        message = "AnyDesk reports offline." if status == "offline" else "AnyDesk online status unavailable."
        log_event(state.computer_name, message)
        return None

    if state.address and 0 < state.next_id_minute - minute <= ANYDESK_ID_MINUTES:
        return state.address
    try:
        address = anydesk_output(executable, "--get-id").replace(" ", "")
    except (OSError, subprocess.SubprocessError) as exc:
        log_event(state.computer_name, f"AnyDesk ID lookup failed ({exc}).")
        return None
    if not re.fullmatch(r"[0-9]{9,10}", address):
        log_event(state.computer_name, "AnyDesk lookup returned no valid ID.")
        return None
    state.address = address
    state.next_id_minute = minute + ANYDESK_ID_MINUTES
    return address


def linux_anydesk_restart_command():
    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise RuntimeError("systemctl is unavailable")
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


def restart_anydesk_service(computer_name, windows_service, attempt):
    try:
        # A nonempty lock file's modification time records the last attempt.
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
        log_event(computer_name, f"Restarting {service_name} after repeated AnyDesk failures.")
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


def check_anydesk(state, minute, attempt, restart_on_failure, restart_before):
    computer_name = state.computer_name
    windows_service = None
    if sys.platform == "win32":
        executable, windows_service = find_windows_anydesk()
    else:
        executable = shutil.which("anydesk")
        if not executable and sys.platform == "darwin" and MACOS_ANYDESK_EXECUTABLE.is_file():
            executable = str(MACOS_ANYDESK_EXECUTABLE)

    # Require a fresh ID on recovery, even if verification is delayed or fails.
    if state.followup is not None:
        state.next_id_minute = 0

    # Discard a pending failure after a long gap or a clock correction.
    if abs(minute - state.next_probe_minute) > ANYDESK_STATUS_MINUTES:
        state.followup = None
        state.next_probe_minute = 0
    due = minute >= state.next_probe_minute
    try:
        service = anydesk_service_status(windows_service)
    except (OSError, subprocess.SubprocessError, psutil.Error) as exc:
        if due:
            log_event(computer_name, f"AnyDesk service state unavailable ({exc}).")
        service = None

    if service not in (None, "running", "stopped"):
        # Let the OS finish starting or stopping the service.
        return None
    # A crash can occur between probes. Give native recovery one tick to finish.
    if service == "stopped" and state.followup != "service":
        log_event(computer_name, "AnyDesk service is stopped.")
        state.followup = "service"
        state.next_probe_minute = minute + 1
        return None
    if not due:
        return None

    if service != "stopped":
        followup = state.followup
        state.followup = None
        state.next_probe_minute = minute + ANYDESK_STATUS_MINUTES
        if not executable:
            log_event(computer_name, "AnyDesk executable not found for this account.")
            return None
        address = probe_anydesk(executable, state, minute)
        if address is not None:
            if followup == "verify":
                log_event(computer_name, "AnyDesk check passed after restart.")
            return address
        if followup != "probe":
            state.followup = "probe"
            state.next_probe_minute = minute + 1
            return None

    if restart_on_failure and service is not None:
        if restart_before is not None and time.monotonic() >= restart_before:
            log_event(computer_name, "AnyDesk restart deferred because too little time remains in this run.")
        elif restart_anydesk_service(computer_name, windows_service, attempt):
            state.followup = "verify"
            state.next_probe_minute = minute + 1
    return None


def read_anydesk_address(computer_name, *, restart_on_failure=False, restart_before=None, for_upload=False):
    try:
        directory = local_state_directory()
        state_path = directory / "anydesk-state.json"
        if not for_upload:
            return read_anydesk_state(state_path, computer_name).address

        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "anydesk-restart").open("a", encoding="ascii") as attempt:
            if not lock_restart_attempt(attempt):
                return None
            state = read_anydesk_state(state_path, computer_name)
            previous = replace(state)
            minute = int(time.time()) // 60
            address = check_anydesk(state, minute, attempt, restart_on_failure, restart_before)
            if state != previous:
                save_state(state_path, state)
            return address
    except (OSError, psutil.Error) as exc:
        log_event(computer_name, f"AnyDesk lookup failed ({exc}).", persist=for_upload)
        return None


def update_computer_field(connection, computer_name, label, sql, value):
    if value is None:
        return
    import psycopg2

    try:
        with connection, connection.cursor() as cursor:
            cursor.execute(sql, (computer_name, value))
    except psycopg2.Error as exc:
        log_event(computer_name, f"{label} database update failed ({exc}).")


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

    computer_name = metrics["computer_name"]
    address = None
    with ExitStack() as stack:
        try:
            connection = psycopg2.connect(
                host=PGHOST,
                port=PGPORT,
                dbname=PGDATABASE,
                user=PGUSER,
                password=PGPASSWORD,
                connect_timeout=5,
                options="-c statement_timeout=5000",
            )
            stack.callback(connection.close)
            with connection, connection.cursor() as cursor:
                cursor.execute(INSERT_SQL, metrics)

            # Report the commit immediately so a timeout in optional work keeps the sample's status.
            print(HEALTH_SAVED, flush=True)
            update_computer_field(connection, computer_name, "IPv4", UPSERT_IP_ADDRESS_SQL, read_primary_ipv4())
            update_computer_field(connection, computer_name, "Username", UPSERT_USERNAME_SQL, read_username())
        finally:
            # Keep local service recovery available when PostgreSQL is down.
            if not health_only:
                address = read_anydesk_address(
                    computer_name, restart_on_failure=restart_anydesk_on_failure,
                    restart_before=restart_before, for_upload=True,
                )
        update_computer_field(connection, computer_name, "AnyDesk", UPSERT_ANYDESK_SQL, address)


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
        message = "Computer details reporting timed out" if uploaded else "Health upload timed out"
        log_event(computer_name, f"{message} after {timeout}s.")
        return uploaded
    except OSError as exc:
        log_event(computer_name, f"Health upload could not start ({exc}).")
        return False

    uploaded = HEALTH_SAVED in result.stdout.splitlines()
    if result.returncode or not uploaded:
        detail = result.stderr.strip() or f"worker exit status {result.returncode}"
        message = "Computer details reporting failed" if uploaded else "Health upload failed"
        log_event(computer_name, f"{message} ({detail}).")
    elif result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)
    return uploaded


def upload_with_wifi_checks(metrics, adapter, restart_anydesk_on_failure, minute, started):
    computer_name = metrics["computer_name"]
    action = None
    overlapping = False
    allow_restart = False
    with ExitStack() as stack:
        try:
            directory = local_state_directory()
            directory.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context((directory / "wifi.lock").open("a+b"))
            if lock_restart_attempt(lock):
                state_path = directory / "wifi-state.json"
                state = read_wifi_state(state_path)
                reconnecting = state.verify_pending
                action = due_wifi_recovery(state_path, state, minute, adapter, computer_name)
                allow_restart = state.internet_available and not reconnecting and action is None
                if action == "cycle" and adapter == "":
                    adapter = find_wifi_adapter()
            else:
                # Another invocation may be cycling Wi-Fi. Keep this invocation's health sample.
                overlapping = True
        except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            action = None
            log_event(computer_name, f"Internet monitoring failed ({exc}).")

        try:
            return upload_metrics(
                metrics, health_only=overlapping or action == "cycle",
                restart_anydesk_on_failure=restart_anydesk_on_failure and allow_restart,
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
        help="Print measurements, IPv4, username, and cached AnyDesk ID without connecting to PostgreSQL",
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true",
        help="Suppress success messages; errors still go to stderr",
    )
    parser.add_argument(
        "--no-restart-anydesk", dest="restart_anydesk_on_failure", action="store_false",
        help="Disable automatic AnyDesk service recovery",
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
            metrics["ip_address"] = read_primary_ipv4()
            metrics["username"] = read_username()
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
