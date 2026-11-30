#!/usr/bin/env python3
"""Collect and upload one computer health measurement, then exit.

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

Schedule a task:
    python3 tasks.py add

Example Linux prompts:
    Task name: computer_health
    Command to run: /usr/bin/python3 /home/username/ida-scripts/monitor_computer_health.py --quiet
    Run how often? (5m, 2h, 1d, 1w): 1m

Replace username and adjust the paths as necessary. Use the absolute path
to the Python interpreter with the required dependencies installed.
On Linux, optionally prefix the command with
/usr/bin/flock -n /tmp/ida-computer-health-$USER.lock
to prevent overlapping runs. On macOS/Windows, use the appropriate
absolute paths and ensure COMPUTER_NAME is available to the scheduled task.

Manage the task:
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
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import psutil

SCRIPT_DIR = Path(__file__).resolve().parent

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


def find_windows_anydesk_executable():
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
                return str(executable)
        except (OSError, psutil.Error):
            continue

    try:
        for process in psutil.process_iter(["name", "exe"]):
            name = (process.info["name"] or "").casefold()
            if name == "anydesk.exe" and process.info["exe"]:
                return process.info["exe"]
    except (OSError, psutil.Error):
        pass

    return shutil.which("AnyDesk.exe")


def read_anydesk_address(computer_name):
    try:
        if sys.platform == "win32":
            executable = find_windows_anydesk_executable()
        else:
            executable = shutil.which("anydesk")
        if not executable:
            return None

        result = subprocess.run(
            [executable, "--get-id"], stdin=subprocess.DEVNULL,
            capture_output=True, check=True,
            encoding="ascii", errors="replace", timeout=5,
        )
    except (OSError, psutil.Error, subprocess.SubprocessError) as exc:
        print(f"{computer_name}: AnyDesk lookup failed: {exc}", file=sys.stderr)
        return None

    address = result.stdout.strip().replace(" ", "")
    if re.fullmatch(r"[0-9]{9,10}", address):
        return address
    return None


def insert_metrics(metrics):
    # Import only for real uploads; dry runs need neither credentials nor a driver.
    import psycopg2

    try:
        from psql_credentials import PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD
    except ImportError as exc:
        raise RuntimeError(
            "Copy a valid psql_credentials.py into ida-scripts with "
            "PGHOST, PGPORT, PGDATABASE, PGUSER and PGPASSWORD."
        ) from exc

    # One attempt per invocation. A failed upload is left as a missing sample;
    # the next scheduled invocation will collect a fresh measurement.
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
        address = read_anydesk_address(computer_name)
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
            insert_metrics(metrics)
            if not args.quiet:
                print(f"{metrics['time'].isoformat()} | {computer_name}: health measurement uploaded")
        return 0
    except Exception as exc:
        print(f"{computer_name}: health monitoring failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
