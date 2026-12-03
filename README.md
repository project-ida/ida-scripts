# ida-scripts
A collection of scripts that don't yet require their own repository

## Computer health monitoring

Setup, scheduling, and recovery permissions are documented in
[monitor_computer_health.py](monitor_computer_health.py).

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
