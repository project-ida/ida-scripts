import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import monitor_computer_health as monitor


class PrimaryIPv4Tests(unittest.TestCase):
    def test_udp_socket_selects_the_local_ipv4(self):
        with patch.object(monitor.socket, "socket") as socket_factory:
            sock = socket_factory.return_value.__enter__.return_value
            sock.getsockname.return_value = ("192.0.2.10", 50000)

            self.assertEqual(monitor.read_primary_ipv4(), "192.0.2.10")

        socket_factory.assert_called_once_with(monitor.socket.AF_INET, monitor.socket.SOCK_DGRAM)
        self.assertEqual(sock.method_calls, [call.connect(("1.1.1.1", 80)), call.getsockname()])

    def test_no_ipv4_route_returns_none(self):
        with patch.object(monitor.socket, "socket") as socket_factory:
            sock = socket_factory.return_value.__enter__.return_value
            sock.connect.side_effect = OSError("Network is unreachable")

            self.assertIsNone(monitor.read_primary_ipv4())


class UsernameTests(unittest.TestCase):
    def test_windows_username_preserves_spaces(self):
        with (
            patch.object(monitor.sys, "platform", "win32"),
            patch.object(monitor.psutil, "Process") as process,
        ):
            process.return_value.username.return_value = r"LAB\Lab User"
            self.assertEqual(monitor.read_username(), "Lab User")

    def test_linux_username_uses_the_effective_uid(self):
        getpwuid = MagicMock(return_value=SimpleNamespace(pw_name="Lab User"))
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.os, "geteuid", return_value=1001, create=True),
            patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwuid=getpwuid)}),
        ):
            self.assertEqual(monitor.read_username(), "Lab User")
        getpwuid.assert_called_once_with(1001)


class ComputerHealthConnectivityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.metrics = {
            "computer_name": "test-pc",
            "time": datetime.now(timezone.utc),
            "boot_time": datetime.fromtimestamp(0, timezone.utc),
        }
        if sys.platform.startswith("linux"):
            self.adapter = ""
        elif sys.platform == "win32":
            self.adapter = "Wi-Fi 2"
        else:
            self.adapter = "en0"
        stack.enter_context(patch.dict(os.environ, {"COMPUTER_NAME": "test-pc"}))
        stack.enter_context(patch.object(monitor, "local_state_directory", return_value=self.directory))
        self.collect = stack.enter_context(patch.object(monitor, "collect_metrics", return_value=self.metrics))
        self.read_ipv4 = stack.enter_context(patch.object(monitor, "read_primary_ipv4", return_value=None))
        self.read_username = stack.enter_context(patch.object(monitor, "read_username", return_value=None))
        self.find_adapter = stack.enter_context(patch.object(monitor, "find_wifi_adapter", return_value=self.adapter))
        self.sleep = stack.enter_context(patch.object(monitor.time, "sleep"))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def tick(self, minute, *options):
        with patch.object(monitor.time, "time", return_value=1_800_000_000 + minute * 60):
            return monitor.main(["--quiet", *options])

    def test_upload_runs_every_tick_and_connectivity_is_checked_every_five(self):
        probes = []
        uploads = []

        def worker(arguments, timeout, *, input_data=None):
            if arguments[0] == "--probe-https":
                probes.append(arguments[1])
                return subprocess.CompletedProcess(arguments, 0, "", "")
            uploads.append(arguments[1])
            if len(uploads) == 1:
                return subprocess.CompletedProcess(arguments, 1, "", "database unavailable")
            return subprocess.CompletedProcess(arguments, 0, monitor.HEALTH_SAVED + "\n", "")

        with (
            patch.object(monitor, "run_worker", side_effect=worker),
            patch.object(monitor, "run_wifi_command") as wifi,
        ):
            self.assertEqual([self.tick(minute) for minute in range(6)], [1, 0, 0, 0, 0, 0])
        self.assertEqual(self.collect.call_count, 6)
        self.assertEqual(uploads, ["restart-anydesk"] * 6)
        self.assertEqual(probes, [monitor.PROBE_HOSTS[0]] * 2)
        self.find_adapter.assert_not_called()
        wifi.assert_not_called()

    def test_confirmation_upload_reset_and_verification_are_ordered(self):
        events = []
        results = iter(("offline", "offline", None))

        def probe():
            events.append("probe")
            return next(results)

        def upload(metrics, *, health_only, restart_anydesk_on_failure):
            events.append(("upload", health_only, restart_anydesk_on_failure))
            return True

        def wifi(command, operation, computer_name):
            events.append(operation)
            return True

        with (
            patch.object(monitor, "internet_check_error", side_effect=probe),
            patch.object(monitor, "upload_metrics", side_effect=upload),
            patch.object(monitor, "run_wifi_command", side_effect=wifi),
        ):
            for minute in (0, 0, 1, 2, 3):
                self.assertEqual(self.tick(minute), 0)
        self.assertEqual(events, [
            "probe", ("upload", False, False), ("upload", False, False),
            "probe", ("upload", True, False), "disable", "enable",
            "probe", ("upload", False, False), ("upload", False, True),
        ])
        self.find_adapter.assert_called_once_with()
        self.sleep.assert_called_once_with(monitor.WIFI_OFF_SECONDS)

    def test_database_timeout_still_allows_due_wifi_recovery(self):
        with (
            patch.object(monitor, "internet_check_error", return_value="offline"),
            patch.object(monitor, "run_wifi_command", return_value=True) as wifi,
            patch.object(monitor, "run_worker", side_effect=subprocess.TimeoutExpired("upload", 12)),
        ):
            self.assertEqual(self.tick(0), 1)
            wifi.assert_not_called()
            self.assertEqual(self.tick(1), 1)
        self.assertEqual([item.args[1] for item in wifi.call_args_list], ["disable", "enable"])
        log = (self.directory / "computer_health.log").read_text(encoding="utf-8")
        self.assertIn("Health upload timed out after 12s.", log)
        self.assertIn("Health monitor finished the recovery tick", log)

    def test_opt_out_keeps_connectivity_checks_and_uploads(self):
        with (
            patch.object(monitor, "internet_check_error", return_value="offline") as probe,
            patch.object(monitor, "upload_metrics", return_value=True) as upload,
            patch.object(monitor, "run_wifi_command") as wifi,
        ):
            self.assertEqual(self.tick(0, "--no-restart-wifi"), 0)
            self.assertEqual(self.tick(1, "--no-restart-wifi"), 0)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(upload.call_count, 2)
        self.find_adapter.assert_not_called()
        wifi.assert_not_called()

    def test_explicit_adapter_bypasses_discovery(self):
        commands = (["disable"], ["enable"])
        with (
            patch.object(monitor, "internet_check_error", return_value="offline"),
            patch.object(monitor, "upload_metrics", return_value=True),
            patch.object(monitor, "wifi_reset_commands", return_value=commands) as reset_commands,
            patch.object(monitor, "run_wifi_command", return_value=True) as wifi,
        ):
            self.assertEqual(self.tick(0, "--restart-wifi", "Wi-Fi 2"), 0)
            self.assertEqual(self.tick(1, "--wifi-adapter", "Wi-Fi 2"), 0)
        self.find_adapter.assert_not_called()
        self.assertEqual(reset_commands.call_args_list, [call("Wi-Fi 2")] * 3)
        self.assertEqual([item.args[0] for item in wifi.call_args_list], list(commands))

    def test_discovery_timeout_preserves_health_upload_and_anydesk(self):
        self.find_adapter.side_effect = subprocess.TimeoutExpired("adapter discovery", 5)
        with (
            patch.object(monitor, "internet_check_error", return_value="offline"),
            patch.object(monitor, "upload_metrics", return_value=True) as upload,
            patch.object(monitor, "run_wifi_command") as wifi,
        ):
            self.assertEqual(self.tick(0), 0)
            self.assertEqual(self.tick(1), 0)
        upload.assert_called_with(self.metrics, health_only=False, restart_anydesk_on_failure=False)
        wifi.assert_not_called()

    def test_each_https_host_gets_its_own_timeout(self):
        with patch.object(monitor, "run_worker", side_effect=[
            subprocess.TimeoutExpired("first probe", monitor.HTTPS_PROBE_TIMEOUT),
            subprocess.CompletedProcess("fallback probe", 0, "", ""),
        ]) as worker:
            self.assertIsNone(monitor.internet_check_error())
        self.assertEqual(worker.call_args_list, [
            call(["--probe-https", host], monitor.HTTPS_PROBE_TIMEOUT) for host in monitor.PROBE_HOSTS
        ])

    def test_failed_commands_retry_only_enable_and_persist_cooldown(self):
        disable, enable = monitor.wifi_reset_commands(self.adapter)
        command_results = [
            subprocess.TimeoutExpired(disable, monitor.WIFI_COMMAND_TIMEOUT),
            subprocess.CalledProcessError(1, enable, stderr="permission denied"),
            subprocess.CalledProcessError(1, enable, stderr="permission denied"),
            subprocess.CompletedProcess(enable, 0),
        ]
        state_path = self.directory / "wifi-state.json"
        probes = ["offline", "offline", None, "offline", "offline"]
        with (
            patch.object(monitor, "internet_check_error", side_effect=probes),
            patch.object(monitor, "upload_metrics", return_value=True) as upload,
            patch.object(monitor.subprocess, "run", side_effect=command_results) as command,
            redirect_stdout(None),
            redirect_stderr(None),
        ):
            self.assertEqual(self.tick(0), 0)
            self.assertEqual(self.tick(1), 0)
            state = monitor.read_wifi_state(state_path)
            self.assertEqual(state.pending_adapter, self.adapter)
            self.assertEqual(self.tick(2), 0)
            self.assertEqual(monitor.read_wifi_state(state_path).pending_adapter, self.adapter)
            upload.assert_called_with(self.metrics, health_only=False, restart_anydesk_on_failure=False)
            self.assertEqual(self.tick(3), 0)
            self.assertIsNone(monitor.read_wifi_state(state_path).pending_adapter)
            for minute in (4, 5, 6):
                self.assertEqual(self.tick(minute), 0)
        self.assertEqual([item.args[0] for item in command.call_args_list], [disable, enable, enable, enable])
        self.assertTrue(all(item.kwargs["timeout"] == monitor.WIFI_COMMAND_TIMEOUT
                            for item in command.call_args_list))
        self.assertEqual(monitor.read_wifi_state(state_path).last_attempt, state.last_attempt)
        self.sleep.assert_not_called()
        log = (self.directory / "computer_health.log").read_text(encoding="utf-8")
        for message in ("Wi-Fi disable failed", "Wi-Fi enable failed", "Retrying Wi-Fi enable",
                        "connectivity verified", "Wi-Fi recovery is on cooldown"):
            self.assertIn(message, log)

    def test_wifi_state_preserves_pending_recovery_from_profile_version(self):
        state_path = self.directory / "wifi-state.json"
        state_path.write_text(
            '{"followup_minute": 20, "last_attempt": 1000, "pending_adapter": "", '
            '"verify_pending": true, "profile_activation_attempted": false}',
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.read_wifi_state(state_path),
            monitor.WifiState(followup_minute=20, last_attempt=1000, pending_adapter="", verify_pending=True),
        )

    def test_overlap_can_upload_but_cannot_probe_or_restart(self):
        def wifi(command, operation, computer_name):
            if operation == "disable":
                self.assertEqual(self.tick(1), 0)
            return True

        with (
            patch.object(monitor, "internet_check_error", return_value="offline") as probe,
            patch.object(monitor, "upload_metrics", return_value=True) as upload,
            patch.object(monitor, "run_wifi_command", side_effect=wifi) as commands,
        ):
            self.assertEqual(self.tick(0), 0)
            self.assertEqual(self.tick(1), 0)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(upload.call_count, 3)
        self.assertEqual(upload.call_args.kwargs, {
            "health_only": True, "restart_anydesk_on_failure": False,
        })
        self.assertEqual([item.args[1] for item in commands.call_args_list], ["disable", "enable"])

    def test_dry_run_leaves_state_read_only(self):
        self.read_ipv4.return_value = "192.0.2.10"
        self.read_username.return_value = "Lab User"
        with (
            patch.object(monitor, "anydesk_output") as anydesk,
            patch.object(monitor, "run_worker") as worker,
            redirect_stdout(io.StringIO()) as display,
        ):
            self.assertEqual(self.tick(0, "--dry-run"), 0)
        self.assertEqual(list(self.directory.iterdir()), [])
        anydesk.assert_not_called()
        worker.assert_not_called()
        readings = json.loads(display.getvalue())
        self.assertIsNone(readings["anydesk_address"])
        self.assertEqual(readings["ip_address"], "192.0.2.10")
        self.assertEqual(readings["username"], "Lab User")

    def test_anydesk_timeout_keeps_successful_health_commit(self):
        committed = (monitor.HEALTH_SAVED + "\n").encode("ascii")
        with patch.object(monitor, "run_worker", side_effect=subprocess.TimeoutExpired(
            "upload", monitor.UPLOAD_WITH_ANYDESK_TIMEOUT, output=committed,
        )):
            self.assertTrue(monitor.upload_metrics(
                self.metrics, health_only=False, restart_anydesk_on_failure=True,
            ))

    def anydesk_tick(self, minute, restart=True):
        with patch.object(monitor.time, "time", return_value=1_800_000_000 + minute * 60):
            return monitor.read_anydesk_address("test-pc", restart_on_failure=restart, for_upload=True)

    def test_linux_service_every_minute_status_every_15_and_id_daily(self):
        unit = subprocess.CompletedProcess("systemctl", 0, "ActiveState=active\nLoadState=loaded\n")
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(monitor.subprocess, "run", return_value=unit) as systemctl,
            patch.object(monitor, "anydesk_output", side_effect=[
                "Online", "123 456 789", "online", "online", "online", "987654321",
            ]) as cli,
        ):
            reports = [self.anydesk_tick(minute) for minute in range(16)]
            self.assertEqual(reports, ["123456789"] + [None] * 14 + ["123456789"])
            self.assertEqual(systemctl.call_count, 16)
            self.assertEqual(systemctl.call_args.args[0], [
                "/usr/bin/systemctl", "show", "--property=LoadState,ActiveState", "anydesk.service",
            ])
            self.assertIsNone(self.anydesk_tick(15))
            self.assertEqual(self.anydesk_tick(31), "123456789")  # Missed the due minute.
            self.assertEqual(monitor.read_anydesk_address("test-pc"), "123456789")
            self.assertIsNone(monitor.read_anydesk_address("another-pc"))
            self.assertEqual(self.anydesk_tick(1440), "987654321")
        self.assertEqual([item.args[1] for item in cli.call_args_list], [
            "--get-status", "--get-id", "--get-status", "--get-status", "--get-status", "--get-id",
        ])

    def test_windows_service_gets_a_chance_to_recover_before_restart(self):
        service = MagicMock()
        service.start_type.return_value = "automatic"
        service.status.side_effect = ["running", "stopped", "start_pending", "running", "stopped", "stopped"]
        with (
            patch.object(monitor.sys, "platform", "win32"),
            patch.object(monitor, "lock_restart_attempt", return_value=True),
            patch.object(monitor, "find_windows_anydesk", return_value=("AnyDesk.exe", service)),
            patch.object(monitor, "anydesk_output", side_effect=[
                "Online", "123456789", "Online", "987654321",
            ]) as cli,
            patch.object(monitor, "restart_anydesk_service", return_value=True) as restart,
        ):
            self.assertEqual(self.anydesk_tick(0), "123456789")
            self.assertIsNone(self.anydesk_tick(1))
            self.assertIsNone(self.anydesk_tick(2))
            self.assertEqual(self.anydesk_tick(3), "987654321")
            self.assertIsNone(self.anydesk_tick(4))
            restart.assert_not_called()
            self.assertIsNone(self.anydesk_tick(5))
        self.assertEqual(restart.call_count, 1)
        self.assertIs(restart.call_args.args[1], service)
        self.assertEqual(service.status.call_count, 6)
        self.assertEqual([item.args[1] for item in cli.call_args_list], ["--get-status", "--get-id"] * 2)

    def test_offline_with_cached_id_requires_confirmation_and_rechecks_after_restart(self):
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", side_effect=[
                "online", "123456789", "Offline", "offline", "Online", "987654321", "Online",
            ]) as cli,
            patch.object(monitor, "restart_anydesk_service", return_value=True) as restart,
        ):
            self.assertEqual(self.anydesk_tick(0), "123456789")
            self.assertIsNone(self.anydesk_tick(15))
            self.assertIsNone(self.anydesk_tick(15))
            restart.assert_not_called()
            self.assertIsNone(self.anydesk_tick(16))
            restart.assert_called_once()
            self.assertEqual(self.anydesk_tick(17), "987654321")
            self.assertEqual(self.anydesk_tick(32), "987654321")
        self.assertEqual([item.args[1] for item in cli.call_args_list], [
            "--get-status", "--get-id", "--get-status", "--get-status", "--get-status", "--get-id", "--get-status",
        ])
        log = (self.directory / "computer_health.log").read_text()
        self.assertIn("AnyDesk reports offline", log)
        self.assertIn("AnyDesk check passed after restart", log)

    def test_failed_id_lookup_after_restart_cannot_report_the_cached_id(self):
        connection = self.mock_database()
        cursor = connection.cursor.return_value.__enter__.return_value
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", side_effect=[
                "online", "123456789", "offline", "offline",
                "online", subprocess.TimeoutExpired("get-id", 5), "online", "987654321",
            ]),
            patch.object(monitor, "restart_anydesk_service", return_value=True) as restart,
            redirect_stdout(io.StringIO()),
        ):
            for minute in (0, 15, 16, 17, 18):
                with patch.object(monitor.time, "time", return_value=1_800_000_000 + minute * 60):
                    monitor.insert_metrics(self.metrics)
        restart.assert_called_once()
        health = call(monitor.INSERT_SQL, self.metrics)
        self.assertEqual(cursor.execute.call_args_list, [
            health, call(monitor.UPSERT_ANYDESK_SQL, ("test-pc", "123456789")),
            health, health, health,
            health, call(monitor.UPSERT_ANYDESK_SQL, ("test-pc", "987654321")),
        ])

    def test_anydesk_lock_blocks_duplicate_probes_during_recovery(self):
        with (
            (self.directory / "anydesk-restart").open("a") as lock,
            patch.object(monitor, "check_anydesk") as check,
        ):
            self.assertTrue(monitor.lock_restart_attempt(lock))
            self.assertIsNone(self.anydesk_tick(0))
            check.assert_not_called()

    def test_failed_daily_id_refresh_retries_without_reporting_the_old_id(self):
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", side_effect=[
                "online", "123456789", "online", "invalid", "online", "987654321",
            ]),
            patch.object(monitor, "restart_anydesk_service") as restart,
        ):
            self.assertEqual(self.anydesk_tick(0), "123456789")
            self.assertIsNone(self.anydesk_tick(1440))
            self.assertEqual(self.anydesk_tick(1441), "987654321")
            restart.assert_not_called()

    def test_macos_bundle_is_checked_for_online_status(self):
        executable = self.directory / "AnyDesk"
        executable.touch()
        with (
            patch.object(monitor.sys, "platform", "darwin"),
            patch.object(monitor.shutil, "which", return_value=None),
            patch.object(monitor, "MACOS_ANYDESK_EXECUTABLE", executable),
            patch.object(monitor, "anydesk_output", return_value="offline") as cli,
            patch.object(monitor, "restart_anydesk_service") as restart,
        ):
            self.assertIsNone(self.anydesk_tick(0))
            self.assertIsNone(self.anydesk_tick(1))
        self.assertEqual(cli.call_args_list, [call(str(executable), "--get-status", timeout=3, check=False)] * 2)
        restart.assert_not_called()
        self.assertIn("AnyDesk reports offline", (self.directory / "computer_health.log").read_text())

    def test_unavailable_status_never_refreshes_the_cached_address(self):
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", side_effect=[
                "online", "123456789", "", subprocess.TimeoutExpired("status", 3),
            ]),
            patch.object(monitor, "restart_anydesk_service") as restart,
        ):
            self.assertEqual(self.anydesk_tick(0), "123456789")
            self.assertIsNone(self.anydesk_tick(15))
            self.assertIsNone(self.anydesk_tick(16, restart=False))
            self.assertIsNone(self.anydesk_tick(17))
            self.assertEqual(monitor.read_anydesk_address("test-pc"), "123456789")
            restart.assert_not_called()
        self.assertIn("AnyDesk online status unavailable", (self.directory / "computer_health.log").read_text())

    def test_offline_anydesk_id_is_not_refreshed_if_restart_fails(self):
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", return_value="offline"),
            patch.object(monitor, "restart_anydesk_service", return_value=False) as restart,
        ):
            self.assertIsNone(self.anydesk_tick(0))
            self.assertIsNone(self.anydesk_tick(1))
            self.assertIsNone(self.anydesk_tick(2))
            restart.assert_called_once()

    def test_unknown_service_state_cannot_trigger_recovery(self):
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(monitor.subprocess, "run", side_effect=[
                subprocess.TimeoutExpired("systemctl", 3),
                subprocess.CompletedProcess("systemctl", 0, "LoadState=not-found\nActiveState=inactive\n"),
            ]),
            patch.object(monitor, "anydesk_output", return_value="offline"),
            patch.object(monitor, "restart_anydesk_service") as restart,
        ):
            self.assertIsNone(self.anydesk_tick(0))
            self.assertIsNone(self.anydesk_tick(1))
            restart.assert_not_called()

    def test_service_recovery_during_database_outage_uses_existing_sudo_rule_and_cooldown(self):
        self.mock_database()
        failed = subprocess.CompletedProcess("systemctl", 0, "LoadState=loaded\nActiveState=failed\n")
        restarted = subprocess.CompletedProcess("sudo", 0)
        started = int(monitor.time.time())
        with (
            patch.object(sys.modules["psycopg2"], "connect", side_effect=RuntimeError("DB down")),
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.os, "geteuid", return_value=1000, create=True),
            patch.object(monitor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(monitor.subprocess, "run", side_effect=[
                failed, failed, restarted, failed, failed,
            ]) as command,
            patch.object(monitor, "anydesk_output") as cli,
        ):
            for minute in range(4):
                with (
                    patch.object(monitor.time, "time", return_value=started + minute * 60),
                    self.assertRaisesRegex(RuntimeError, "DB down"),
                ):
                    monitor.insert_metrics(self.metrics)
        self.assertEqual(command.call_count, 5)
        self.assertEqual(command.call_args_list[2].args[0], [
            "sudo", "-n", "--", "/usr/bin/systemctl", "restart", "anydesk.service",
        ])
        cli.assert_not_called()

    def test_only_confirmed_online_reports_advance_dashboard_timestamp(self):
        connection = self.mock_database()
        cursor = connection.cursor.return_value.__enter__.return_value
        with (
            patch.object(monitor.sys, "platform", "linux"),
            patch.object(monitor.shutil, "which", return_value="/usr/bin/anydesk"),
            patch.object(monitor, "anydesk_service_status", return_value="running"),
            patch.object(monitor, "anydesk_output", side_effect=["online", "123456789", "", "online", "987654321"]),
            redirect_stdout(io.StringIO()),
        ):
            for minute in (0, 1, 15, 16):
                with patch.object(monitor.time, "time", return_value=1_800_000_000 + minute * 60):
                    monitor.insert_metrics(self.metrics)
        health = call(monitor.INSERT_SQL, self.metrics)
        report = call(monitor.UPSERT_ANYDESK_SQL, ("test-pc", "123456789"))
        recovered = call(monitor.UPSERT_ANYDESK_SQL, ("test-pc", "987654321"))
        self.assertEqual(cursor.execute.call_args_list, [health, report, health, health, health, recovered])

    def mock_database(self):
        connection = MagicMock()
        modules = {
            "psycopg2": SimpleNamespace(connect=lambda **kwargs: connection, Error=RuntimeError),
            "psql_credentials": SimpleNamespace(
                PGHOST="localhost", PGPORT=5432, PGDATABASE="test", PGUSER="test", PGPASSWORD="",
            ),
        }
        database = patch.dict(sys.modules, modules)
        database.start()
        self.addCleanup(database.stop)
        return connection

    def test_ipv4_and_username_update_without_an_anydesk_id(self):
        self.read_ipv4.return_value = "192.0.2.10"
        self.read_username.return_value = "Lab User"
        for health_only in (False, True):
            with (
                self.subTest(health_only=health_only),
                patch.object(monitor, "read_anydesk_address", return_value=None),
                redirect_stdout(io.StringIO()),
            ):
                connection = self.mock_database()
                monitor.insert_metrics(self.metrics, health_only=health_only)
                cursor = connection.cursor.return_value.__enter__.return_value
                self.assertEqual(cursor.execute.call_args_list, [
                    call(monitor.INSERT_SQL, self.metrics),
                    call(monitor.UPSERT_IP_ADDRESS_SQL, ("test-pc", "192.0.2.10")),
                    call(monitor.UPSERT_USERNAME_SQL, ("test-pc", "Lab User")),
                ])
                self.assertEqual(connection.__exit__.call_args_list, [call(None, None, None)] * 3)

    def test_username_updates_without_an_ipv4_address(self):
        self.read_username.return_value = "Lab User"
        connection = self.mock_database()
        with redirect_stdout(io.StringIO()):
            monitor.insert_metrics(self.metrics, health_only=True)
        cursor = connection.cursor.return_value.__enter__.return_value
        self.assertEqual(cursor.execute.call_args_list, [
            call(monitor.INSERT_SQL, self.metrics),
            call(monitor.UPSERT_USERNAME_SQL, ("test-pc", "Lab User")),
        ])

    def test_ipv4_update_error_still_allows_username_and_anydesk_updates(self):
        self.read_ipv4.return_value = "192.0.2.10"
        self.read_username.return_value = "Lab User"
        connection = self.mock_database()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, RuntimeError("permission denied for column ip_address"), None, None]
        with (
            patch.object(monitor, "read_anydesk_address", return_value="123456789"),
            redirect_stdout(io.StringIO()) as output,
        ):
            monitor.insert_metrics(self.metrics)
        self.assertIn(monitor.HEALTH_SAVED, output.getvalue())
        cursor.execute.assert_has_calls([
            call(monitor.UPSERT_USERNAME_SQL, ("test-pc", "Lab User")),
            call(monitor.UPSERT_ANYDESK_SQL, ("test-pc", "123456789")),
        ])
        self.assertIn("IPv4 database update failed", (self.directory / "computer_health.log").read_text())

    def test_anydesk_update_error_is_logged_after_health_sample_commits(self):
        connection = self.mock_database()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, RuntimeError("permission denied for table computers")]
        with (
            patch.object(monitor, "read_anydesk_address", return_value="123456789"),
            redirect_stdout(io.StringIO()) as output,
        ):
            monitor.insert_metrics(self.metrics)
        self.assertIn(monitor.HEALTH_SAVED, output.getvalue())
        self.assertEqual(connection.__exit__.call_args_list[0], call(None, None, None))
        self.assertIn("AnyDesk database update failed (permission denied for table computers)",
                      (self.directory / "computer_health.log").read_text())

    def test_platform_commands(self):
        with patch.object(monitor.sys, "platform", "win32"):
            off, on = monitor.wifi_reset_commands("Wi-Fi 2")
            self.assertEqual(off[1:], ["interface", "set", "interface", "name=Wi-Fi 2", "admin=disabled"])
            self.assertEqual(on[-1], "admin=enabled")
        with patch.object(monitor.sys, "platform", "linux"):
            self.assertEqual(monitor.wifi_reset_commands(""), (
                ["nmcli", "radio", "wifi", "off"], ["nmcli", "radio", "wifi", "on"],
            ))
        with patch.object(monitor.sys, "platform", "darwin"):
            self.assertEqual(monitor.wifi_reset_commands("en1")[1], [
                "/usr/sbin/networksetup", "-setairportpower", "en1", "on",
            ])


class WifiAdapterDiscoveryTests(unittest.TestCase):
    def test_windows_discovers_the_actual_adapter_name(self):
        with (
            patch.object(monitor.sys, "platform", "win32"),
            patch.object(monitor.subprocess, "run", return_value=subprocess.CompletedProcess(
                "discovery", 0, "Wi-Fi 2\n", "",
            )) as run,
        ):
            self.assertEqual(monitor.find_wifi_adapter(), "Wi-Fi 2")
        self.assertIn("Get-NetAdapter -Physical", run.call_args.args[0][-1])
        self.assertEqual(run.call_args.kwargs["timeout"], monitor.WIFI_COMMAND_TIMEOUT)

    def test_windows_discovery_requires_one_adapter(self):
        for output, message in (("", "No Wi-Fi adapter"), ("Wi-Fi\nWi-Fi 2\n", "Multiple Wi-Fi adapters")):
            with (
                self.subTest(output=output),
                patch.object(monitor.sys, "platform", "win32"),
                patch.object(monitor.subprocess, "run", return_value=subprocess.CompletedProcess(
                    "discovery", 0, output, "",
                )),
                self.assertRaisesRegex(RuntimeError, message),
            ):
                monitor.find_wifi_adapter()

    def test_macos_discovers_wifi_among_hardware_ports(self):
        ports = "Hardware Port: Ethernet\nDevice: en0\n\nHardware Port: Wi-Fi\nDevice: en1\n"
        with (
            patch.object(monitor.sys, "platform", "darwin"),
            patch.object(monitor.subprocess, "run", return_value=subprocess.CompletedProcess(
                "discovery", 0, ports, "",
            )),
        ):
            self.assertEqual(monitor.find_wifi_adapter(), "en1")
