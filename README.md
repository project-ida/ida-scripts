# ida-scripts
A collection of scripts that don't yet require their own repository

## ROOT downloads for notebooks

`app_plot_waveforms.py` also serves original ROOT files through:

```text
GET /root-files/download?computer=...&dir=...&file=...
```

Use the exact `computer`, `dir`, and `file` values from a `root_files` database
row. The route looks up that row, checks that the resolved file stays beneath
`ROOT_BASE_DIR` (including symlinks), and sends the file as an attachment. It
supports HTTP range requests and streams the existing file without extracting
waveforms or loading the whole file into Python memory. Unknown or missing
files return 404; missing parameters or paths escaping the mount return 400.

To enable downloads on Nucleonics, update this file in the deployed checkout
and restart the existing waveform service using its usual service manager.
The PostgreSQL connection and Synology mount configuration stay the same, and
the route is available on the existing port 8080. If a reverse proxy is used,
forward `/root-files/download` to the same app as the waveform routes. The
`libs/root_files_api.py` client and waveform extraction starter notebook live
in `arpa-e-experiments`.

Run the download-route tests with the viewer's Python dependencies installed:

```sh
python -m unittest discover -s tests -v
```

The tests use a temporary SQLite index and files; no production database,
credentials, or Synology mount is needed.

## Computer health monitoring

`monitor_computer_health.py` takes one system-health sample, inserts it into the
existing `computer_health` TimescaleDB hypertable, and exits. It does not send
Telegram messages, create tables, or require `ida-devices` to be installed.

Install dependencies in the Python environment used for scheduled runs:

```sh
python3 -m pip install psutil psycopg2-binary
```

Copy the existing `psql_credentials.py` beside the script (the same five
PGHOST, PGPORT, PGDATABASE, PGUSER and PGPASSWORD settings used by
`ida-devices`). Credentials files are gitignored; never commit them.

The `COMPUTER_NAME` environment variable is required and must match the name
used by the acquisition scripts. If it is missing, the monitor exits with an
error without collecting or uploading a sample. To configure it, run:

```sh
python3 set_env.py
```

Enter `COMPUTER_NAME` as the variable name and the assigned IDA computer name
as the value. Open a new terminal before testing. On Linux/macOS, `set_env.py`
also adds the variable at the top of the current user's crontab, so there is
no need to repeat it in individual cron entries. Use the same user account
for configuration and scheduling; check the setting with `crontab -l`.

Test without accessing the database, then perform one real upload:

```sh
python3 monitor_computer_health.py --dry-run
python3 monitor_computer_health.py
```

For once-per-minute monitoring on Linux, edit the user's crontab with
`crontab -e`. Replace the example absolute paths, including the Python
interpreter, with those on the computer:

```cron
* * * * * /usr/bin/flock -n /tmp/ida-computer-health-$USER.lock /home/cf/ida-scripts/.venv/bin/python /home/cf/ida-scripts/monitor_computer_health.py --quiet
```

By default disk capacity and free space are measured on the filesystem
containing the script. Use `--path /path/to/data` if experimental data are
stored on a different filesystem. CPU utilisation is sampled over one second;
RAM available, swap usage, disk space and boot time are collected using psutil.
Timestamps are timezone-aware and PostgreSQL displays them in the session's
configured timezone (MIT time for the experiments database).

The database must already contain the agreed `computer_health` table. Its
retention policy manages historical storage centrally. Failed uploads exit
with a nonzero status and are not buffered or retried; the next cron run
takes a fresh measurement. `--quiet` suppresses successful upload messages,
not errors. Keep the existing disk and memory alerts until the central
alerting service is deployed and tested.
