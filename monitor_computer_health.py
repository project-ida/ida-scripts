#!/usr/bin/env python3
"""Send one computer health measurement to PostgreSQL, then exit.

Collect CPU utilisation (one-second sample), total and available RAM,
total and used swap, total and free disk space, and system boot time.
Insert one row into the existing computer_health TimescaleDB hypertable.
No Telegram alerts, table creation, or ida-devices installation are needed.

Setup (run from ida-scripts):
    python3 -m pip install psutil psycopg2-binary

Copy psql_credentials.py beside this script (the same PGHOST, PGPORT,
PGDATABASE, PGUSER and PGPASSWORD variables used by ida-devices).
Credentials files are gitignored; never commit them.

Computer name:
    python3 set_env.py

Enter COMPUTER_NAME as the variable name and the existing assigned IDA
computer name as its value. Open a new terminal before testing. On
Linux/macOS, set_env.py also adds the variable to the user's crontab.
The older ida-devices/scripts/set-computer-name.sh only sets .bashrc;
if the computer was configured using that script, reuse the same name
with set_env.py so cron can see it. Verify with printenv COMPUTER_NAME
and crontab -l. Use the same user account for setup and scheduling.

A missing or blank COMPUTER_NAME causes an error and no database write.

Test and run:
    python3 monitor_computer_health.py --dry-run
    python3 monitor_computer_health.py
    python3 monitor_computer_health.py --path /path/to/data --quiet

Schedule with the existing cross-platform task manager:
    python3 tasks.py add

Example Linux prompts:
    Task name: computer_health
    Command to run: /usr/bin/python3 /home/username/ida-scripts/monitor_computer_health.py --quiet
    Run how often? (5m, 2h, 1d, 1w): 1m

Replace username with your actual Linux username and adjust the repository
path if necessary. Use the absolute path to the Python interpreter in which
the dependencies are installed (for example, the output of which python3
in the intended Python environment). If using a virtual environment, use
its Python executable instead of /usr/bin/python3.

Optionally, on Linux, prefix the command with
/usr/bin/flock -n /tmp/ida-computer-health-$USER.lock
to prevent overlapping scheduled runs.

On macOS or Windows, use the appropriate absolute Python and script paths.
On Windows, ensure the scheduled process sees COMPUTER_NAME.

To inspect or change the schedule:
    python3 tasks.py list
    python3 tasks.py edit
    python3 tasks.py remove

The default disk path is the directory containing this script. Use --path
if experimental data are on another filesystem. Timestamps are timezone-aware;
PostgreSQL displays them in its session timezone (MIT time for experiments).
The existing hypertable must be created beforehand, with its 30-day retention
policy managed centrally. Failed uploads exit nonzero and are not buffered or
retried; the next scheduled run takes a fresh sample. --quiet suppresses
success messages, not errors. Keep existing disk and memory alerts until
central alerting has been deployed and tested.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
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
        "boot_time": datetime.fromtimestamp(psutil.boot_time(), timezone.utc),
    }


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--path", type=Path, default=SCRIPT_DIR,
        help="Path on the filesystem to monitor (default: script directory)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the measured values without connecting to PostgreSQL",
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
