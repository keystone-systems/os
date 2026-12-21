#!/usr/bin/env python3
"""Unit tests for modules/os/scripts/smartmon-metrics.py."""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

if len(sys.argv) < 2:
    raise SystemExit("Usage: test-smartmon-metrics.py <path-to-smartmon-metrics.py>")

SCRIPT_PATH = pathlib.Path(sys.argv[1]).resolve()
spec = importlib.util.spec_from_file_location("smartmon_metrics", SCRIPT_PATH)
assert spec and spec.loader
smartmon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smartmon)


class SmartmonMetricsTest(unittest.TestCase):
    def test_nvme_healthy_metrics(self) -> None:
        sample = {
            "device": {"name": "/dev/nvme0", "protocol": "NVMe"},
            "model_name": "Samsung SSD 990 PRO 2TB",
            "serial_number": "S73WNJ0W935536A",
            "firmware_version": "3B2QJXD7",
            "smart_status": {"passed": True},
            "temperature": {"current": 41},
            "power_on_time": {"hours": 1000},
            "nvme_smart_health_information_log": {
                "critical_warning": 0,
                "available_spare": 100,
                "available_spare_threshold": 10,
                "percentage_used": 29,
                "data_units_read": 1000,
                "data_units_written": 2000,
                "media_errors": 0,
            },
        }
        lines, had_error, standby, identity = smartmon.parse_device_metrics(
            "/dev/nvme0", "nvme", 0, sample, now=1700000000.0
        )
        self.assertFalse(had_error)
        self.assertFalse(standby)
        assert identity is not None
        self.assertEqual(identity["serial"], "S73WNJ0W935536A")
        text = "\n".join(lines)
        self.assertIn('smartctl_device_nvme_percentage_used{device="nvme0",model="Samsung SSD 990 PRO 2TB",serial="S73WNJ0W935536A"} 29', text)
        self.assertIn('smartctl_device_nvme_data_units_written_bytes{device="nvme0",model="Samsung SSD 990 PRO 2TB",serial="S73WNJ0W935536A"} 1024000000', text)

    def test_standby_corroboration_and_fail_closed(self) -> None:
        lines, had_error, standby, _ = smartmon.parse_device_metrics(
            "/dev/sdb", "sat", 200, {"power_mode": {"ata_value": 0, "name": "STANDBY"}}, standby_checked=True
        )
        self.assertFalse(had_error)
        self.assertTrue(standby)
        self.assertEqual(lines, [])

        # Uncorroborated exit code 3 or 200 MUST fail closed.
        for rc in (3, 200):
            lines_e, err_e, st_e, _ = smartmon.parse_device_metrics("/dev/sdc", "sat", rc, {}, standby_checked=True)
            self.assertTrue(err_e)
            self.assertFalse(st_e)
            self.assertEqual(lines_e, [])

    def test_renumbered_standby_disk_matched_by_stable_hw_id(self) -> None:
        disk_a = {
            "device": {"name": "/dev/sda", "protocol": "ATA"},
            "model_name": "WDC WD140EDGZ",
            "serial_number": "SER-AAA",
            "firmware_version": "85.00A85",
            "smart_status": {"passed": True},
        }
        disk_b = {
            "device": {"name": "/dev/sdb", "protocol": "ATA"},
            "model_name": "WDC WD140EDGZ",
            "serial_number": "SER-BBB",
            "firmware_version": "85.00A85",
            "smart_status": {"passed": True},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(pathlib.Path(tmp) / "known-devices.json")

            def run1(args: list[str], timeout: int = 10):
                if "--scan" in args:
                    return 0, {"devices": [{"name": "/dev/sda", "type": "sat"}, {"name": "/dev/sdb", "type": "sat"}]}
                return (0, disk_a) if "/dev/sda" in args else (0, disk_b)

            with (
                mock.patch.object(smartmon, "run_smartctl", side_effect=run1),
                mock.patch.object(
                    smartmon,
                    "resolve_device_hardware_ids",
                    side_effect=lambda d: {"ata-WDC_SER-AAA"} if d == "/dev/sda" else {"ata-WDC_SER-BBB"},
                ),
            ):
                smartmon.collect(state_file=state_file, now=1700000100.0)

            def run2(args: list[str], timeout: int = 10):
                if "--scan" in args:
                    return 0, {"devices": [{"name": "/dev/sda", "type": "sat"}, {"name": "/dev/sdb", "type": "sat"}]}
                if "/dev/sda" in args:
                    return 200, {"power_mode": {"ata_value": 0, "name": "STANDBY"}}
                return 0, {**disk_a, "device": {"name": "/dev/sdb", "protocol": "ATA"}}

            with (
                mock.patch.object(smartmon, "run_smartctl", side_effect=run2),
                mock.patch.object(
                    smartmon,
                    "resolve_device_hardware_ids",
                    side_effect=lambda d: {"ata-WDC_SER-BBB"} if d == "/dev/sda" else {"ata-WDC_SER-AAA"},
                ),
            ):
                out2 = smartmon.collect(state_file=state_file, now=1700000400.0)
            assert out2 is not None
            self.assertIn("smartctl_scrape_missing_devices_total 0", out2)
            self.assertIn('smartctl_device_standby{device="sdb",model="WDC WD140EDGZ",serial="SER-BBB",protocol="ata"} 1', out2)

    def test_missing_disk_expires_after_ttl(self) -> None:
        disk = {
            "device": {"name": "/dev/sda", "protocol": "ATA"},
            "model_name": "WDC WD140EDGZ",
            "serial_number": "SER-RETIRED",
            "firmware_version": "85.00A85",
            "smart_status": {"passed": True},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(pathlib.Path(tmp) / "known-devices.json")

            def run1(args: list[str], timeout: int = 10):
                if "--scan" in args:
                    return 0, {"devices": [{"name": "/dev/sda", "type": "sat"}]}
                return 0, disk

            with (
                mock.patch.object(smartmon, "run_smartctl", side_effect=run1),
                mock.patch.object(smartmon, "resolve_device_hardware_ids", return_value=set()),
            ):
                smartmon.collect(state_file=state_file, now=1700000000.0, missing_ttl_days=30)

            with mock.patch.object(smartmon, "run_smartctl", return_value=(0, {})):
                out_missing = smartmon.collect(state_file=state_file, now=1700000000.0 + 3600, missing_ttl_days=30)
                assert out_missing is not None
                self.assertIn("smartctl_scrape_missing_devices_total 1", out_missing)
                out = smartmon.collect(state_file=state_file, now=1700000000.0 + 3600 + 31 * 86400, missing_ttl_days=30)
            assert out is not None
            self.assertIn("smartctl_scrape_missing_devices_total 0", out)
            self.assertNotIn("SER-RETIRED", out)

    def test_smartless_vm_scan_without_devices_key_succeeds(self) -> None:
        with mock.patch.object(smartmon, "run_smartctl", return_value=(0, {"smartctl": {"version": [7, 5]}})):
            output = smartmon.collect(now=1700000000.0)
        assert output is not None
        self.assertIn("smartctl_scrape_devices_total 0", output)
        self.assertIn("smartctl_scrape_errors_total 0", output)

    def test_initial_standby_disk_tracked_and_detected_if_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(pathlib.Path(tmp) / "known-devices.json")

            def run_standby(args: list[str], timeout: int = 10):
                if "--scan" in args:
                    return 0, {"devices": [{"name": "/dev/sda", "type": "sat"}]}
                return 200, {"power_mode": {"ata_value": 0, "name": "STANDBY"}}

            with (
                mock.patch.object(smartmon, "run_smartctl", side_effect=run_standby),
                mock.patch.object(smartmon, "resolve_device_hardware_ids", return_value={"ata-WDC_SER-INIT"}),
            ):
                out1 = smartmon.collect(state_file=state_file, now=1700000100.0)
            assert out1 is not None
            self.assertIn("smartctl_scrape_uninitialized_devices_total 1", out1)

            with mock.patch.object(smartmon, "run_smartctl", return_value=(0, {"devices": []})):
                out2 = smartmon.collect(state_file=state_file, now=1700000400.0)
            assert out2 is not None
            self.assertIn("smartctl_scrape_missing_devices_total 1", out2)

    def test_timeout_and_stdout_no_state_mutation(self) -> None:
        with mock.patch.object(
            smartmon.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["smartctl"], timeout=10),
        ):
            rc, data = smartmon.run_smartctl(["--json", "-a", "/dev/sda"])
        self.assertEqual(rc, -1)
        self.assertIsNone(data)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
