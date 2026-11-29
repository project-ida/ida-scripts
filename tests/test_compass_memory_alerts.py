import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import monitor_compass_memory as monitor


class CompassMemoryAlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.send_telegram = Mock(return_value=True)
        self.args = self.parse_args()

    def parse_args(self, *options):
        with patch.object(sys, "argv", ["monitor_compass_memory.py", *options]):
            return monitor.parse_args()

    def sample_at(self, now, available_gib, *, used_swap_gib=0, processes=()):
        memory = {
            "MemAvailable": int(available_gib * monitor.KIB_PER_GIB),
            "SwapTotal": 8 * monitor.KIB_PER_GIB,
            "SwapFree": (8 - used_swap_gib) * monitor.KIB_PER_GIB,
        }
        with (
            patch.object(monitor.time, "time", return_value=now),
            patch.object(monitor, "send_telegram", self.send_telegram),
            redirect_stdout(io.StringIO()),
        ):
            monitor.maybe_alert(self.folder, "acquisition-pc", memory, list(processes), self.args)

    def test_ram_warning_requires_five_minutes_below_eight_gib(self):
        self.sample_at(1000, 7)
        self.sample_at(1299, 7)
        self.sample_at(1300, 8)
        self.sample_at(1330, 7)
        self.sample_at(1629, 7)
        self.send_telegram.assert_not_called()

        self.sample_at(1630, 7)
        self.sample_at(5600, 7)
        self.send_telegram.assert_called_once()
        message = self.send_telegram.call_args.args[0]
        self.assertIn("CoMPASS memory warning", message)
        self.assertIn("Check the acquisition computer soon", message)
        self.assertIn("Available RAM: 7.00 GiB (threshold 8 GiB)", message)

    def test_critical_escalates_immediately_and_rearms_after_recovery(self):
        self.sample_at(1000, 7)
        self.sample_at(1300, 7)
        self.sample_at(1330, 4, used_swap_gib=6)
        self.send_telegram.assert_called_once()

        self.sample_at(1360, 3, used_swap_gib=6)
        self.assertEqual(self.send_telegram.call_count, 2)
        message = self.send_telegram.call_args.args[0]
        self.assertIn("CRITICAL CoMPASS memory alert", message)
        self.assertIn("Computer: `acquisition-pc`", message)
        self.assertIn("Check the acquisition computer now", message)
        self.assertIn("Available RAM: 3.00 GiB (threshold 4 GiB)", message)
        self.assertIn("Swap used: 75%", message)

        self.sample_at(5000, 3, used_swap_gib=7)
        self.sample_at(5030, 8)
        self.sample_at(5060, 3)
        self.assertEqual(self.send_telegram.call_count, 2)

        self.sample_at(5090, 8)
        self.sample_at(5390, 8)
        self.sample_at(5420, 3)
        self.assertEqual(self.send_telegram.call_count, 3)
        self.assertIn("CRITICAL", self.send_telegram.call_args.args[0])

    def test_critical_bypasses_persisted_cooldown_and_subsumes_ram_warning(self):
        monitor.save_alert_state(self.folder / "alert_state.json", {"in_alarm": True, "next_attempt": 4000})

        self.sample_at(1000, 3, used_swap_gib=6)
        self.sample_at(1030, 7, used_swap_gib=6)
        self.sample_at(5000, 7, used_swap_gib=6)
        self.send_telegram.assert_called_once()
        self.assertIn("CRITICAL", self.send_telegram.call_args.args[0])

    def test_failed_critical_send_retries_on_its_own_timer(self):
        self.send_telegram.side_effect = [False, False, True]
        self.sample_at(1000, 7)
        self.sample_at(1300, 7)
        self.sample_at(1330, 3)
        self.assertEqual(self.send_telegram.call_count, 2)
        self.assertIn("CRITICAL", self.send_telegram.call_args.args[0])

        self.sample_at(1629, 3)
        self.assertEqual(self.send_telegram.call_count, 2)
        self.sample_at(1630, 3)
        self.sample_at(1930, 3)
        self.assertEqual(self.send_telegram.call_count, 3)

    def test_process_and_swap_still_trigger_standalone_warnings(self):
        process = {
            "name": "CoMPASSPlot",
            "pid": 123,
            "rss": 3 * monitor.KIB_PER_GIB,
            "swap": monitor.KIB_PER_GIB,
        }
        self.sample_at(1000, 12, processes=[process])
        self.sample_at(1100, 12, used_swap_gib=6)
        self.send_telegram.assert_called_once()
        self.assertIn("CoMPASSPlot (PID 123): 4.0 GiB RAM+swap", self.send_telegram.call_args.args[0])

        self.sample_at(4600, 12, used_swap_gib=6)
        self.assertEqual(self.send_telegram.call_count, 2)
        self.assertIn("Swap used: 75%", self.send_telegram.call_args.args[0])

        self.sample_at(4630, 7, used_swap_gib=6)
        self.sample_at(4930, 7, used_swap_gib=6)
        self.assertEqual(self.send_telegram.call_count, 3)
        self.assertIn("Available RAM: 7.00 GiB", self.send_telegram.call_args.args[0])

    def test_zero_warning_threshold_preserves_existing_ram_opt_out(self):
        self.args = self.parse_args("--available-alert-gib", "0")
        self.sample_at(1000, 3)
        self.sample_at(1300, 3)
        self.send_telegram.assert_not_called()

        self.args = self.parse_args("--available-alert-gib", "0", "--critical-available-gib", "4")
        self.sample_at(1330, 3)
        self.send_telegram.assert_called_once()
        self.assertIn("CRITICAL", self.send_telegram.call_args.args[0])
