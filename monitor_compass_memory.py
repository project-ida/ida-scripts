#!/usr/bin/env python3
r"""
monitor_compass_memory.py
-------------------------

Monitor the memory used by CAEN CoMPASS (especially CoMPASSPlot) and the
computer's remaining RAM and swap. Record timestamped CSV samples and send
rate-limited Telegram warnings before memory exhaustion kills the desktop.

This script is designed for Ubuntu/Linux and Python 3.10+; it uses only the
Python standard library for monitoring. Telegram uses the EXISTING files in
ida-scripts:

    telegram_notifier.py        (already in the public repository)
    telegram_credentials.py     (local credentials; gitignored, DO NOT commit)

The credentials file should define TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
The notifier needs the 'requests' module. Check with:

    python3 -c 'import requests'

If missing on Ubuntu 24.04: sudo apt install python3-requests

QUICK TEST (from the directory where this script is installed):

    python3 monitor_compass_memory.py --once
    python3 monitor_compass_memory.py --test-telegram
    python3 monitor_compass_memory.py --help

--once takes and saves one sample WITHOUT issuing threshold alerts.
--test-telegram explicitly sends one test message to the existing bot.
Regular operation samples every 30 seconds, even when CoMPASS is stopped.

RECOMMENDED: RUN AS A SYSTEMD *SYSTEM* SERVICE

A system service runs outside the GNOME/Tilix graphical login session, so the
monitor can remain active if that desktop session crashes or logs out.
Set up the service on each Ubuntu computer as follows.

1. Check that the repository is checked out at ~/ida-scripts and that
   telegram_credentials.py is alongside telegram_notifier.py.

2. Open the local service file:

    sudo nano /etc/systemd/system/compass-memory-monitor.service

   Paste the block below. Before saving, replace every YOUR_USERNAME with
   your Ubuntu login name (run id -un in a terminal to check).

    [Unit]
    Description=CoMPASS memory monitor
    After=local-fs.target

    [Service]
    Type=simple
    User=YOUR_USERNAME
    WorkingDirectory=/home/YOUR_USERNAME/ida-scripts
    ExecStart=/usr/bin/python3 -u /home/YOUR_USERNAME/ida-scripts/monitor_compass_memory.py
    LogsDirectory=compass-memory-monitor
    Restart=always
    RestartSec=10
    NoNewPrivileges=true

    [Install]
    WantedBy=multi-user.target

   LogsDirectory makes /var/log/compass-memory-monitor writable by the
   service account.

3. Start the monitor now and enable it on every system boot:

    sudo systemctl daemon-reload
    sudo systemctl enable --now compass-memory-monitor.service

4. Check status, logs, and CSV output:

    systemctl status compass-memory-monitor.service --no-pager
    sudo journalctl -u compass-memory-monitor.service -n 30 --no-pager
    ls -lh /var/log/compass-memory-monitor/
    tail -n 12 "/var/log/compass-memory-monitor/compass_memory_$(date +%F).csv"

   After pulling a Python update in the checkout, restart the monitor:

    sudo systemctl restart compass-memory-monitor.service

   To stop the monitor and disable it at boot:

    sudo systemctl disable --now compass-memory-monitor.service

DETAILS

- The logger records a SYSTEM row plus CoMPASS/CoMPASSPlot/CAENDPPServer and
  the five largest remaining processes by RSS+swap each sample. It uses /proc
  and does not interact with the DAQ or ROOT files.
- Below 8 GiB available RAM for five minutes sends a warning. The first sample
  below 4 GiB sends a critical alert asking you to check the computer now.
  Each level sends once per RAM incident. Five minutes at or above the warning
  threshold re-arms both alerts. Use --available-alert-gib and
  --critical-available-gib to adjust these thresholds.
- Swap and process warnings are included in RAM alerts. Outside RAM incidents,
  a CoMPASS process reaching 4 GiB RSS+swap or swap reaching 75% used sends a
  warning, with hourly reminders while the problem persists. Use
  --process-alert-gib and --swap-alert-percent to adjust those thresholds and
  --cooldown-minutes to adjust the reminders.
- Alert state survives a service restart. Failed sends retry after five minutes
  while the condition persists. Stopping CoMPASS alone is not treated as a fault.
- CSV files are written outside Git: systemd uses its LogsDirectory, while
  direct/manual invocation defaults to ~/.local/state/compass-memory-monitor.
  One file per local calendar day is retained for 14 days. Times include the
  machine's UTC offset so MIT/UK timestamps can be compared accurately.
- The hostname identifies the computer unless COMPUTER_NAME is exported to
  the service environment. No shell profile variable is required.
- The script only monitors and warns; it never kills or restarts acquisition.
  Normal /proc RSS figures may include shared memory and are approximate.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import socket
import sys
import time
from datetime import date, datetime, timedelta

COMPASS_NAMES = {"CoMPASS", "CoMPASSPlot", "CAENDPPServer"}
CSV_FIELDS = (
    "timestamp", "hostname", "pid", "process", "rss_mib", "swap_mib",
    "vsize_mib", "available_ram_mib", "used_swap_mib", "total_swap_mib",
)
KIB_PER_GIB = 1024 * 1024
RAM_PERSISTENCE_SECONDS = 5 * 60
TELEGRAM_RETRY_SECONDS = 5 * 60


def read_meminfo() -> dict[str, int]:
    """Read system-wide values in KiB from Linux /proc/meminfo."""
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            key, value = line.split(":", 1)
            if key in {"MemAvailable", "SwapTotal", "SwapFree"}:
                values[key] = int(value.split()[0])
    return values


def read_processes() -> list[dict]:
    """Read process names and memory without spawning external commands."""
    result = []
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                fields = {}
                with open(f"{entry.path}/status", encoding="ascii") as handle:
                    for line in handle:
                        if line.startswith(("Name:", "VmRSS:", "VmSwap:", "VmSize:")):
                            key, value = line.split(":", 1)
                            fields[key] = value.strip().split()[0]
                result.append({
                    "pid": int(entry.name),
                    "name": fields.get("Name", "?"),
                    "rss": int(fields.get("VmRSS", 0)),
                    "swap": int(fields.get("VmSwap", 0)),
                    "vsize": int(fields.get("VmSize", 0)),
                })
            except (OSError, ValueError, IndexError):
                # Processes come and go during each /proc scan.
                continue
    return result


def sample() -> tuple[dict[str, int], list[dict]]:
    return read_meminfo(), read_processes()


def log_directory(override: str | None) -> Path:
    if override:
        return Path(override).expanduser()
    if os.environ.get("LOGS_DIRECTORY"):
        return Path(os.environ["LOGS_DIRECTORY"].split(":")[0])
    return Path.home() / ".local" / "state" / "compass-memory-monitor"


def write_csv(folder: Path, when: datetime, hostname: str,
              memory: dict[str, int], procs: list[dict], top_n: int) -> Path:
    """Write a SYSTEM row and selected process rows to a daily CSV file."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"compass_memory_{when.date().isoformat()}.csv"
    new_file = not path.exists() or path.stat().st_size == 0

    selected = [p for p in procs if p["name"] in COMPASS_NAMES]
    included = {p["pid"] for p in selected}
    for p in sorted(procs, key=lambda x: x["rss"] + x["swap"], reverse=True)[:top_n]:
        if p["pid"] not in included:
            selected.append(p)
            included.add(p["pid"])

    base = {
        "timestamp": when.isoformat(timespec="seconds"),
        "hostname": hostname,
        "available_ram_mib": round(memory["MemAvailable"] / 1024, 1),
        "used_swap_mib": round((memory["SwapTotal"] - memory["SwapFree"]) / 1024, 1),
        "total_swap_mib": round(memory["SwapTotal"] / 1024, 1),
    }
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow({**base, "pid": 0, "process": "SYSTEM"})
        for p in selected:
            writer.writerow({
                **base,
                "pid": p["pid"],
                "process": p["name"],
                "rss_mib": round(p["rss"] / 1024, 1),
                "swap_mib": round(p["swap"] / 1024, 1),
                "vsize_mib": round(p["vsize"] / 1024, 1),
            })
    return path


def delete_old_csv(folder: Path, today: date, retention_days: int) -> None:
    """Bound disk usage without touching files other than our own dated CSVs."""
    oldest = today - timedelta(days=retention_days - 1)
    for path in folder.glob("compass_memory_*.csv"):
        try:
            stamp = path.stem.removeprefix("compass_memory_")
            if date.fromisoformat(stamp) < oldest:
                path.unlink()
        except (ValueError, OSError) as exc:
            print(f"Could not prune {path}: {exc}", file=sys.stderr, flush=True)


def send_telegram(message: str) -> bool:
    """Use the existing ida-scripts Telegram helper and local credentials."""
    script_dir = Path(__file__).resolve().parent
    if not (script_dir / "telegram_credentials.py").is_file():
        print("Telegram not configured: local telegram_credentials.py is missing.",
              file=sys.stderr, flush=True)
        return False
    try:
        if str(script_dir) not in sys.path:
            sys.path.insert(0, str(script_dir))
        from telegram_notifier import send_telegram_alert
        return bool(send_telegram_alert(message))
    except Exception as exc:
        print(f"Telegram send failed: {exc}", file=sys.stderr, flush=True)
        return False


def process_and_swap_warnings(memory: dict[str, int], procs: list[dict],
                              args: argparse.Namespace) -> list[str]:
    warnings = []
    if args.process_alert_gib > 0:
        for p in procs:
            if p["name"] in COMPASS_NAMES:
                gib = (p["rss"] + p["swap"]) / KIB_PER_GIB
                if gib >= args.process_alert_gib:
                    warnings.append(
                        f"{p['name']} (PID {p['pid']}): {gib:.1f} GiB RAM+swap "
                        f"({p['rss'] / KIB_PER_GIB:.1f} GiB resident)"
                    )
    total_swap = memory["SwapTotal"]
    if total_swap and args.swap_alert_percent > 0:
        percent = 100 * (total_swap - memory["SwapFree"]) / total_swap
        if percent >= args.swap_alert_percent:
            warnings.append(f"Swap used: {percent:.0f}%")
    return warnings


def ram_alert_level(incident: dict, available_gib: float, now: float,
                    args: argparse.Namespace) -> str | None:
    """Track low RAM and recovery, and return the level reached by this sample."""
    recovery_gib = max(args.available_alert_gib, args.critical_available_gib)
    if recovery_gib == 0:
        incident.clear()
        return None

    if available_gib >= recovery_gib:
        incident.pop("low_since", None)
        if incident:
            recovery_since = incident.setdefault("recovery_since", now)
            if now - recovery_since >= RAM_PERSISTENCE_SECONDS:
                incident.clear()
        return None

    incident.pop("recovery_since", None)
    low_since = incident.setdefault("low_since", now)
    if 0 < args.critical_available_gib and available_gib < args.critical_available_gib:
        return "critical"
    if now - low_since >= RAM_PERSISTENCE_SECONDS:
        return "warning"
    return None


def load_alert_state(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as handle:
            obj = json.load(handle)
        if isinstance(obj, dict):
            return obj
    except (OSError, ValueError):
        pass
    return {}


def save_alert_state(path: Path, state: dict) -> None:
    """Write atomically so an interrupted process does not corrupt alert state."""
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, path)


def send_memory_alert(hostname: str, level: str, action: str, issues: list[str]) -> bool:
    title = (
        "🚨 *CRITICAL CoMPASS memory alert*" if level == "critical" else "⚠️ *CoMPASS memory warning*"
    )
    lines = [title, f"Computer: `{hostname}`", action]
    lines.extend(f"- {issue}" for issue in issues)
    sent = send_telegram("\n".join(lines))
    result = "Telegram sent" if sent else "Telegram unavailable"
    print(f"Memory {level} ({result}): " + " | ".join(issues), flush=True)
    return sent


def maybe_alert(folder: Path, hostname: str, memory: dict[str, int],
                procs: list[dict], args: argparse.Namespace) -> None:
    now = time.time()
    state_path = folder / "alert_state.json"
    previous = load_alert_state(state_path)
    state = previous.copy()
    stored_incident = state.get("ram")
    incident = stored_incident.copy() if isinstance(stored_incident, dict) else {}
    available_gib = memory["MemAvailable"] / KIB_PER_GIB
    level = ram_alert_level(incident, available_gib, now, args)
    issues = process_and_swap_warnings(memory, procs, args)
    if not issues and state.get("in_alarm"):
        state.update(in_alarm=False, next_attempt=0)

    if level and incident.get("sent_level") not in (level, "critical"):
        retry_key = f"{level}_retry_at"
        if now >= incident.get(retry_key, 0):
            if level == "critical":
                threshold = args.critical_available_gib
                action = "Check the acquisition computer now. Memory exhaustion can stop the run."
            else:
                threshold = args.available_alert_gib
                action = "Check the acquisition computer soon and arrange a response if available RAM keeps falling."
            details = [f"Available RAM: {available_gib:.2f} GiB (threshold {threshold:g} GiB)", *issues]
            if send_memory_alert(hostname, level, action, details):
                incident["sent_level"] = level
                incident.pop(retry_key, None)
                if issues:
                    state.update(in_alarm=True, next_attempt=now + args.cooldown_minutes * 60)
            else:
                incident[retry_key] = now + TELEGRAM_RETRY_SECONDS
    elif not incident and issues and now >= float(state.get("next_attempt", 0)):
        sent = send_memory_alert(hostname, "warning", "Review memory usage on the acquisition computer.", issues)
        delay = args.cooldown_minutes * 60 if sent else TELEGRAM_RETRY_SECONDS
        state.update(in_alarm=True, next_attempt=now + delay)

    if incident:
        state["ram"] = incident
    else:
        state.pop("ram", None)
    if state != previous:
        save_alert_state(state_path, state)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Log CoMPASS and system memory to CSV, with Telegram warnings."
    )
    parser.add_argument("--interval", type=int, default=30, metavar="SECONDS",
                        help="Seconds between samples (default: 30, minimum: 5)")
    parser.add_argument("--log-dir", help="Override the CSV/state log directory")
    parser.add_argument("--retention-days", type=int, default=14,
                        help="Keep daily CSVs for N days (default: 14)")
    parser.add_argument("--top", type=int, default=5,
                        help="Also record the N largest processes (default: 5)")
    parser.add_argument("--process-alert-gib", type=float, default=4.0,
                        help="CoMPASS RSS+swap warning threshold in GiB (0 disables)")
    parser.add_argument("--available-alert-gib", type=float, default=8.0,
                        help="Warn after five minutes below this available RAM in GiB (default: 8, 0 disables)")
    parser.add_argument("--critical-available-gib", type=float,
                        help="Alert immediately below this available RAM in GiB "
                             "(default: 4 with a higher warning threshold, 0 otherwise). "
                             "Use 0 to disable.")
    parser.add_argument("--swap-alert-percent", type=float, default=75.0,
                        help="Swap-used warning threshold (0 disables)")
    parser.add_argument("--cooldown-minutes", type=int, default=60,
                        help="Minutes between standalone swap or process warnings (default: 60)")
    parser.add_argument("--once", action="store_true",
                        help="Write one sample, print summary, no threshold alert")
    parser.add_argument("--test-telegram", action="store_true",
                        help="Send one Telegram test message and exit")
    args = parser.parse_args()
    if args.interval < 5 or args.retention_days < 1 or not 1 <= args.top <= 25:
        parser.error("interval >= 5, retention-days >= 1, and 1 <= top <= 25 required")
    if args.critical_available_gib is None:
        args.critical_available_gib = 4.0 if args.available_alert_gib > 4 else 0.0
    if not all(0 <= threshold < float("inf") for threshold in (
        args.process_alert_gib, args.available_alert_gib, args.critical_available_gib
    )):
        parser.error("RAM thresholds must be finite and nonnegative")
    if 0 < args.available_alert_gib <= args.critical_available_gib:
        parser.error("--critical-available-gib must be below --available-alert-gib when both are enabled")
    if not 0 <= args.swap_alert_percent <= 100 or args.cooldown_minutes < 1:
        parser.error("swap alert must be 0–100%; cooldown-minutes >= 1")
    return args


def main() -> int:
    if not sys.platform.startswith("linux"):
        print("This script requires Linux /proc.", file=sys.stderr)
        return 2
    os.umask(0o077)
    args = parse_args()
    hostname = os.environ.get("COMPUTER_NAME") or socket.gethostname()
    if args.test_telegram:
        ok = send_telegram(f"✅ *CoMPASS memory monitor test*\nComputer: `{hostname}`")
        print("Telegram test succeeded" if ok else "Telegram test failed")
        return 0 if ok else 1

    folder = log_directory(args.log_dir)
    folder.mkdir(parents=True, exist_ok=True)
    print(f"Monitoring memory on {hostname}; CSV directory: {folder}", flush=True)
    last_prune = None
    while True:
        try:
            when = datetime.now().astimezone()
            memory, procs = sample()
            path = write_csv(folder, when, hostname, memory, procs, args.top)
            if last_prune != when.date():
                delete_old_csv(folder, when.date(), args.retention_days)
                last_prune = when.date()
            if args.once:
                print(f"Wrote {path}; available RAM: "
                      f"{memory['MemAvailable'] / KIB_PER_GIB:.2f} GiB; "
                      f"CoMPASS processes: {sum(p['name'] in COMPASS_NAMES for p in procs)}")
                return 0
            maybe_alert(folder, hostname, memory, procs, args)
        except Exception as exc:
            # Monitoring must continue after an individual failed sample.
            print(f"Monitor sample failed: {exc}", file=sys.stderr, flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
