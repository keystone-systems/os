#!/usr/bin/env python3
"""Collect numeric SMART health and NVMe endurance metrics for Prometheus textfile collector.

Runs `smartctl --scan --json` (avoiding `--scan-open` so sleeping HDDs are not
woken during discovery) and queries devices in parallel via `smartctl --json -a`
(with `-n standby,200` for non-NVMe devices), tracks previously observed drive
serials and non-waking hardware IDs in a persistent state file to:
1. Detect individual missing/replaced/renumbered physical disks (`smartctl_device_missing=1`),
2. Preserve last-known health & sector metrics for standby HDDs without spinning
   them up (matching by stable udev/sysfs hardware IDs, never by `/dev/sdX` name),
3. Expire acknowledged or long-absent replaced disks after `--missing-ttl-days` (default 30d),
4. Atomically publish `smartmon.prom` via fsynced `.tmp` -> `.prom` rename.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any

# NVMe specification §5.14.1.2: 1 Data Unit = 1,000 * 512 bytes = 512,000 bytes.
NVME_DATA_UNIT_BYTES = 512_000

# Non-conflicting exit code returned by `smartctl -n standby,200` when a drive is in standby/sleep.
SMARTCTL_STANDBY_EXIT = 200

# Default TTL (days) before an absent/replaced physical disk is pruned from known-devices.json.
DEFAULT_MISSING_TTL_DAYS = 30

# ATA SMART attribute IDs for media/sector health.
ATA_REALLOCATED_SECTORS_ID = 5
ATA_PENDING_SECTORS_ID = 197
ATA_UNCORRECTABLE_SECTORS_ID = 198


def escape_label(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def format_labels(labels: dict[str, str]) -> str:
    parts = [f'{k}="{escape_label(str(v))}"' for k, v in labels.items()]
    return "{" + ",".join(parts) + "}"


def run_smartctl(args: list[str], timeout: int = 10) -> tuple[int, dict[str, Any] | None]:
    """Run smartctl and parse JSON output, handling per-device timeouts safely."""
    try:
        proc = subprocess.run(
            ["smartctl", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return -1, None

    if not proc.stdout.strip():
        return proc.returncode, None
    try:
        return proc.returncode, json.loads(proc.stdout)
    except json.JSONDecodeError:
        return proc.returncode, None


def resolve_device_hardware_ids(dev_path: str) -> set[str]:
    """Resolve stable, non-waking hardware identifiers for a block device via udev/sysfs.

    Reads only tmpfs symlinks under `/dev/disk/by-id` and cached kernel sysfs
    attributes (`/sys/block/<dev>/device/{serial,wwid}`) so sleeping HDDs are
    never spun up.
    """
    ids: set[str] = set()
    real_target = os.path.realpath(dev_path)
    base = os.path.basename(real_target)

    by_id_dir = "/dev/disk/by-id"
    if os.path.isdir(by_id_dir):
        try:
            with os.scandir(by_id_dir) as entries:
                for entry in entries:
                    if "-part" in entry.name:
                        continue
                    try:
                        if os.path.realpath(entry.path) == real_target:
                            ids.add(entry.name)
                    except OSError:
                        continue
        except OSError:
            pass

    for attr in ("serial", "wwid"):
        sysfs_path = f"/sys/block/{base}/device/{attr}"
        try:
            with open(sysfs_path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
                if val:
                    ids.add(f"{attr}:{val}")
        except OSError:
            continue

    return ids


def _serial_matches_hw_ids(serial: str, meta: dict[str, Any], hw_ids: set[str]) -> bool:
    """Return True if a known disk matches the stable hardware IDs of a standby/error device."""
    if not hw_ids:
        return False
    stored_ids = meta.get("hw_ids")
    if isinstance(stored_ids, list) and hw_ids.intersection(str(x) for x in stored_ids):
        return True
    if len(serial) >= 4:
        for hid in hw_ids:
            if hid == f"serial:{serial}" or hid.endswith(f"_{serial}") or hid.endswith(f"-{serial}"):
                return True
    return False


def scan_devices() -> list[dict[str, str]] | None:
    """Return list of {name, type} dicts from `smartctl --scan --json`, or None on scan failure.

    On SMART-less hosts (e.g., VMs), `smartctl --scan --json` exits 0 without a
    `devices` key; that is treated as a valid empty device list `[]`.
    """
    rc, data = run_smartctl(["--scan", "--json"], timeout=10)
    if rc < 0 or (rc & 3) != 0 or not isinstance(data, dict):
        return None
    raw_devices = data.get("devices")
    if raw_devices is None:
        return []
    if not isinstance(raw_devices, list):
        return None
    devices: list[dict[str, str]] = []
    seen: set[str] = set()
    for dev in raw_devices:
        if not isinstance(dev, dict):
            continue
        name = str(dev.get("name", "")).strip()
        dev_type = str(dev.get("type", "")).strip()
        if not name or name in seen:
            continue
        base = os.path.basename(name)
        if base.startswith(("loop", "zram", "zd", "dm-")):
            continue
        seen.add(name)
        devices.append({"name": name, "type": dev_type})
    return devices


def _has_standby_evidence(data: dict[str, Any] | None) -> bool:
    """Return True only when smartctl JSON explicitly corroborates standby/sleep power mode."""
    if not isinstance(data, dict):
        return False
    pm = data.get("power_mode")
    if isinstance(pm, dict):
        name = str(pm.get("name", "")).strip().lower()
        if name in ("standby", "sleep"):
            return True
    elif isinstance(pm, str) and pm.strip().lower() in ("standby", "sleep"):
        return True
    smartctl_obj = data.get("smartctl")
    messages = smartctl_obj.get("messages", []) if isinstance(smartctl_obj, dict) else []
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict):
                text = str(msg.get("string", "")).lower()
                if "standby" in text or "sleep mode" in text:
                    return True
    return False


def is_standby(rc: int, data: dict[str, Any] | None, standby_checked: bool = False) -> bool:
    """Detect ATA/SCSI standby/sleep only when corroborated by smartctl JSON power-mode evidence.

    Fails closed for ambiguous exit codes (such as bitmask 3 = CLI+open error) or
    non-zero exits lacking explicit standby/sleep corroboration in JSON.
    """
    if not standby_checked:
        return False
    return _has_standby_evidence(data)


def extract_ata_attribute_raw(data: dict[str, Any], attr_id: int) -> int | None:
    ata = data.get("ata_smart_attributes")
    table = ata.get("table", []) if isinstance(ata, dict) else []
    if not isinstance(table, list):
        return None
    for row in table:
        if isinstance(row, dict) and row.get("id") == attr_id:
            raw = row.get("raw")
            if isinstance(raw, dict) and isinstance(raw.get("value"), (int, float)):
                return int(raw["value"])
    return None


def parse_device_metrics(
    dev_name: str,
    dev_type: str,
    rc: int,
    data: dict[str, Any] | None,
    now: float | None = None,
    standby_checked: bool = False,
) -> tuple[list[str], bool, bool, dict[str, str] | None]:
    """Parse smartctl JSON for one device into Prometheus metric lines.

    Returns (lines, had_error, standby, identity_dict_or_none).
    - Standby HDDs return ([], False, True, None).
    - Open/parse/timeout/uncorroborated non-zero failures return ([], True, False, None).
    - Partial SMART command failures (exit bit 2 / 4) count as an error while
      still emitting any valid health/wear measurements present in the JSON.
    """
    if is_standby(rc, data, standby_checked=standby_checked):
        return [], False, True, None

    if rc < 0 or not isinstance(data, dict):
        return [], True, False, None

    if rc != 0 and "smart_status" not in data:
        return [], True, False, None

    had_error = bool(rc & 4)
    ts = int(now if now is not None else time.time())

    device_label = os.path.basename(dev_name)
    model = str(data.get("model_name") or data.get("scsi_model_name") or "unknown").strip()
    serial = str(data.get("serial_number") or "unknown").strip()
    firmware = str(data.get("firmware_version") or "unknown").strip()
    dev_obj = data.get("device")
    dev_proto = dev_obj.get("protocol") if isinstance(dev_obj, dict) else None
    protocol = str(dev_proto or dev_type or "unknown").strip().lower()

    base_labels = {
        "device": device_label,
        "model": model,
        "serial": serial,
        "protocol": protocol,
    }
    info_labels = {**base_labels, "firmware": firmware}
    short_labels = {
        "device": device_label,
        "model": model,
        "serial": serial,
    }

    lines: list[str] = [
        f"smartctl_device_info{format_labels(info_labels)} 1",
        f"smartctl_device_missing{format_labels(base_labels)} 0",
        f"smartctl_device_standby{format_labels(base_labels)} 0",
        f"smartctl_device_last_seen_timestamp_seconds{format_labels(base_labels)} {ts}",
    ]

    smart_status = data.get("smart_status")
    if isinstance(smart_status, dict) and isinstance(smart_status.get("passed"), bool):
        healthy = 1 if smart_status["passed"] else 0
        lines.append(f"smartctl_device_smart_healthy{format_labels(base_labels)} {healthy}")

    temp_obj = data.get("temperature")
    temp = temp_obj.get("current") if isinstance(temp_obj, dict) else None
    if isinstance(temp, (int, float)):
        lines.append(f"smartctl_device_temperature_celsius{format_labels(base_labels)} {temp}")

    power_obj = data.get("power_on_time")
    power_on_hours = power_obj.get("hours") if isinstance(power_obj, dict) else None
    if isinstance(power_on_hours, (int, float)):
        lines.append(
            f"smartctl_device_power_on_seconds{format_labels(base_labels)} {int(power_on_hours) * 3600}"
        )

    # NVMe SMART / Health Information Log
    nvme = data.get("nvme_smart_health_information_log")
    if isinstance(nvme, dict):
        if isinstance(nvme.get("percentage_used"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_percentage_used{format_labels(short_labels)} {nvme['percentage_used']}"
            )
        if isinstance(nvme.get("available_spare"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_available_spare_ratio{format_labels(short_labels)} {nvme['available_spare'] / 100.0:.4f}"
            )
        if isinstance(nvme.get("available_spare_threshold"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_available_spare_threshold_ratio{format_labels(short_labels)} {nvme['available_spare_threshold'] / 100.0:.4f}"
            )
        if isinstance(nvme.get("critical_warning"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_critical_warning{format_labels(short_labels)} {int(nvme['critical_warning'])}"
            )
        if isinstance(nvme.get("media_errors"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_media_errors_total{format_labels(short_labels)} {int(nvme['media_errors'])}"
            )
        if isinstance(nvme.get("data_units_written"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_data_units_written_bytes{format_labels(short_labels)} {int(nvme['data_units_written']) * NVME_DATA_UNIT_BYTES}"
            )
        if isinstance(nvme.get("data_units_read"), (int, float)):
            lines.append(
                f"smartctl_device_nvme_data_units_read_bytes{format_labels(short_labels)} {int(nvme['data_units_read']) * NVME_DATA_UNIT_BYTES}"
            )

    # ATA/SATA sector health attributes
    reallocated = extract_ata_attribute_raw(data, ATA_REALLOCATED_SECTORS_ID)
    if reallocated is not None:
        lines.append(
            f"smartctl_device_ata_reallocated_sectors{format_labels(short_labels)} {reallocated}"
        )
    pending = extract_ata_attribute_raw(data, ATA_PENDING_SECTORS_ID)
    if pending is not None:
        lines.append(
            f"smartctl_device_ata_pending_sectors{format_labels(short_labels)} {pending}"
        )
    uncorrectable = extract_ata_attribute_raw(data, ATA_UNCORRECTABLE_SECTORS_ID)
    if uncorrectable is not None:
        lines.append(
            f"smartctl_device_ata_uncorrectable_sectors{format_labels(short_labels)} {uncorrectable}"
        )

    identity = base_labels if serial and serial.lower() != "unknown" else None
    return lines, had_error, False, identity


def load_known_devices(state_file: str | None) -> tuple[dict[str, dict[str, Any]], bool]:
    """Load persisted known-devices state. Returns (known_dict, had_corrupt_state)."""
    if not state_file or not os.path.exists(state_file):
        return {}, False
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}, False
        return {}, True
    except (OSError, json.JSONDecodeError) as exc:
        print(f"warning: failed to read state file {state_file}: {exc}", file=sys.stderr)
        return {}, True


def save_known_devices(state_file: str | None, known: dict[str, dict[str, Any]]) -> None:
    if not state_file:
        return
    write_atomic(state_file, json.dumps(known, indent=2, sort_keys=True) + "\n", mode=0o644)


def render_prometheus(
    metric_lines: list[str],
    devices_total: int,
    errors_total: int,
    missing_total: int,
    now: float,
    uninitialized_total: int = 0,
) -> str:
    header = [
        "# HELP smartctl_device_info Static device inventory from smartctl.",
        "# TYPE smartctl_device_info gauge",
        "# HELP smartctl_device_missing Previously observed physical disk missing from the latest scan (1=missing, 0=present).",
        "# TYPE smartctl_device_missing gauge",
        "# HELP smartctl_device_standby Device was in standby/sleep during the latest poll; cached health preserved (1=standby, 0=active).",
        "# TYPE smartctl_device_standby gauge",
        "# HELP smartctl_device_uninitialized Device has only been observed in standby since state initialization; SMART health not yet sampled (1=uninitialized, 0=sampled).",
        "# TYPE smartctl_device_uninitialized gauge",
        "# HELP smartctl_device_last_seen_timestamp_seconds Unix timestamp of the latest active SMART reading for this device.",
        "# TYPE smartctl_device_last_seen_timestamp_seconds gauge",
        "# HELP smartctl_device_smart_healthy Overall SMART health assessment (1=passed, 0=failed).",
        "# TYPE smartctl_device_smart_healthy gauge",
        "# HELP smartctl_device_temperature_celsius Current device temperature in Celsius.",
        "# TYPE smartctl_device_temperature_celsius gauge",
        "# HELP smartctl_device_power_on_seconds Cumulative power-on time in seconds.",
        "# TYPE smartctl_device_power_on_seconds counter",
        "# HELP smartctl_device_nvme_percentage_used NVMe estimated media wear percentage (0-255).",
        "# TYPE smartctl_device_nvme_percentage_used gauge",
        "# HELP smartctl_device_nvme_available_spare_ratio NVMe remaining spare capacity ratio (0-1).",
        "# TYPE smartctl_device_nvme_available_spare_ratio gauge",
        "# HELP smartctl_device_nvme_available_spare_threshold_ratio NVMe spare warning threshold ratio (0-1).",
        "# TYPE smartctl_device_nvme_available_spare_threshold_ratio gauge",
        "# HELP smartctl_device_nvme_critical_warning NVMe critical warning bitmask (0=ok).",
        "# TYPE smartctl_device_nvme_critical_warning gauge",
        "# HELP smartctl_device_nvme_media_errors_total NVMe media and data integrity errors.",
        "# TYPE smartctl_device_nvme_media_errors_total counter",
        "# HELP smartctl_device_nvme_data_units_written_bytes NVMe cumulative host bytes written (data_units_written * 512000).",
        "# TYPE smartctl_device_nvme_data_units_written_bytes counter",
        "# HELP smartctl_device_nvme_data_units_read_bytes NVMe cumulative host bytes read (data_units_read * 512000).",
        "# TYPE smartctl_device_nvme_data_units_read_bytes counter",
        "# HELP smartctl_device_ata_reallocated_sectors ATA SMART attribute 5 reallocated sectors raw count.",
        "# TYPE smartctl_device_ata_reallocated_sectors gauge",
        "# HELP smartctl_device_ata_pending_sectors ATA SMART attribute 197 current pending sectors raw count.",
        "# TYPE smartctl_device_ata_pending_sectors gauge",
        "# HELP smartctl_device_ata_uncorrectable_sectors ATA SMART attribute 198 offline uncorrectable sectors raw count.",
        "# TYPE smartctl_device_ata_uncorrectable_sectors gauge",
        "# HELP smartctl_scrape_timestamp_seconds Unix timestamp of the latest SMART textfile scrape.",
        "# TYPE smartctl_scrape_timestamp_seconds gauge",
        "# HELP smartctl_scrape_devices_total Number of block devices discovered for SMART scraping.",
        "# TYPE smartctl_scrape_devices_total gauge",
        "# HELP smartctl_scrape_errors_total Number of devices that failed SMART collection in the latest run.",
        "# TYPE smartctl_scrape_errors_total gauge",
        "# HELP smartctl_scrape_missing_devices_total Number of previously observed physical disks absent from the latest scan.",
        "# TYPE smartctl_scrape_missing_devices_total gauge",
        "# HELP smartctl_scrape_uninitialized_devices_total Number of standby disks not yet actively polled for SMART health.",
        "# TYPE smartctl_scrape_uninitialized_devices_total gauge",
    ]
    footer = [
        f"smartctl_scrape_timestamp_seconds {now:.0f}",
        f"smartctl_scrape_devices_total {devices_total}",
        f"smartctl_scrape_errors_total {errors_total}",
        f"smartctl_scrape_missing_devices_total {missing_total}",
        f"smartctl_scrape_uninitialized_devices_total {uninitialized_total}",
    ]
    return "\n".join(header + metric_lines + footer) + "\n"


def _query_one(
    dev: dict[str, str], now: float
) -> tuple[list[str], bool, bool, dict[str, str] | None, set[str], str]:
    name = dev["name"]
    dev_type = dev["type"]
    args = ["--json", "-a"]
    if dev_type:
        args.extend(["-d", dev_type])
    # Never spin up sleeping SATA/SAS HDDs; return non-conflicting exit code 200 on standby.
    standby_checked = "nvme" not in dev_type.lower() and not os.path.basename(name).startswith("nvme")
    if standby_checked:
        args.extend(["-n", f"standby,{SMARTCTL_STANDBY_EXIT}"])
    args.append(name)
    rc, data = run_smartctl(args, timeout=10)
    hw_ids = resolve_device_hardware_ids(name)
    lines, had_error, standby, identity = parse_device_metrics(
        name, dev_type, rc, data, now=now, standby_checked=standby_checked
    )
    return lines, had_error, standby, identity, hw_ids, os.path.basename(name)


def _metric_name(line: str) -> str:
    idx = line.find("{")
    return line[:idx] if idx != -1 else line.split(" ", 1)[0]


def _merge_cached_metrics(prev_metrics: list[str], new_metrics: list[str]) -> list[str]:
    """Merge partial-poll metrics over previous full metrics by metric name.

    New valid observations (e.g. smart_status.passed=False) always override
    prior values, while non-transient metrics omitted by a partial failure are
    preserved (stale cached temperature is never carried forward).
    """
    new_names = {_metric_name(line) for line in new_metrics if isinstance(line, str)}
    preserved = [
        line
        for line in prev_metrics
        if isinstance(line, str)
        and not line.startswith("smartctl_device_temperature_celsius{")
        and _metric_name(line) not in new_names
    ]
    return new_metrics + preserved


def _cached_standby_lines(meta: dict[str, Any], standby_value: int = 1) -> list[str]:
    """Re-emit last known non-transient health/sector metrics for a standby or read-error device.

    Omits transient `smartctl_device_temperature_celsius` so a pre-spindown or
    pre-error temperature spike is not replayed as current temperature.
    """
    cached = meta.get("last_metrics")
    if not isinstance(cached, list):
        return []
    out: list[str] = []
    for line in cached:
        if not isinstance(line, str):
            continue
        if line.startswith("smartctl_device_temperature_celsius{"):
            continue
        if line.startswith("smartctl_device_standby{") and (line.endswith(" 0") or line.endswith(" 1")):
            out.append(line[:-2] + f" {standby_value}")
        else:
            out.append(line)
    return out


def collect_with_state(
    state_file: str | None = None,
    max_workers: int = 8,
    now: float | None = None,
    missing_ttl_days: int = DEFAULT_MISSING_TTL_DAYS,
    forget_serials: set[str] | None = None,
) -> tuple[str | None, dict[str, dict[str, Any]] | None]:
    """Collect SMART metrics in parallel and return (rendered_prom, updated_known_state).

    Returns (None, None) if discovery itself failed, so callers preserve the
    previous textfile snapshot and let `SmartMetricsStale` alert on persistent failure.
    """
    devices = scan_devices()
    if devices is None:
        return None, None

    ts = now if now is not None else time.time()
    known, state_corrupt = load_known_devices(state_file)
    if forget_serials:
        for s in forget_serials:
            known.pop(s, None)

    all_lines: list[str] = []
    errors = 1 if state_corrupt else 0
    seen_serials: set[str] = set()
    # Stable non-waking hardware IDs observed for standby or transient-error devices.
    # Matching strictly by hardware ID (never by /dev/sdX name) guarantees that
    # renumbered standby disks stay matched and replaced disks never resurrect.
    standby_hw_ids: set[str] = set()
    standby_observations: list[tuple[str, set[str]]] = []
    error_hw_ids: set[str] = set()

    if devices:
        workers = max(1, min(max_workers, len(devices)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_query_one, dev, ts) for dev in devices]
            for fut in as_completed(futures):
                try:
                    lines, had_error, standby, identity, hw_ids, dev_base = fut.result()
                except Exception:
                    errors += 1
                    continue
                if had_error:
                    errors += 1
                    if identity is None:
                        error_hw_ids.update(hw_ids)
                elif standby:
                    standby_hw_ids.update(hw_ids)
                    standby_observations.append((dev_base, hw_ids))
                if identity:
                    serial = identity["serial"]
                    seen_serials.add(serial)
                    # Retire any uninitialized standby placeholder that matches this newly woken disk.
                    stale_placeholders = [
                        k
                        for k, m in known.items()
                        if m.get("uninitialized")
                        and (
                            _serial_matches_hw_ids(serial, m, hw_ids)
                            or (not m.get("hw_ids") and m.get("device") == dev_base)
                        )
                    ]
                    for k in stale_placeholders:
                        known.pop(k, None)
                    prev_entry = known.get(serial, {})
                    prev_hw_ids = set(prev_entry.get("hw_ids", []))
                    prev_metrics = prev_entry.get("last_metrics")
                    # Merge partial-poll metrics over previously sampled complete metrics so
                    # new valid health failures override old values without dropping omitted
                    # non-transient metrics (and publish merged metrics on active partial polls too).
                    published_lines = (
                        _merge_cached_metrics(prev_metrics, lines)
                        if had_error and isinstance(prev_metrics, list) and prev_metrics and not prev_entry.get("uninitialized")
                        else lines
                    )
                    all_lines.extend(published_lines)
                    known[serial] = {
                        **identity,
                        "hw_ids": sorted(prev_hw_ids | hw_ids),
                        "last_seen": int(ts),
                        "last_metrics": published_lines,
                    }
                else:
                    all_lines.extend(lines)

    # Reconcile previously observed physical disks not seen actively by serial in this run.
    missing_total = 0
    uninitialized_total = 0
    matched_standby_keys: set[str] = set()
    expired_serials: list[str] = []
    missing_state_changed = False
    ttl_seconds = missing_ttl_days * 86400 if missing_ttl_days > 0 else 0
    for serial, meta in sorted(known.items()):
        if serial in seen_serials:
            continue
        if _serial_matches_hw_ids(serial, meta, standby_hw_ids) or (
            meta.get("uninitialized")
            and not meta.get("hw_ids")
            and any(dev_base == meta.get("device") and not hids for dev_base, hids in standby_observations)
        ):
            matched_standby_keys.add(serial)
            if "missing_since" in meta:
                meta.pop("missing_since", None)
                missing_state_changed = True
            if meta.get("uninitialized"):
                uninitialized_total += 1
            # Preserve last known health & sector metrics without spinning up the HDD.
            all_lines.extend(_cached_standby_lines(meta))
            continue
        if _serial_matches_hw_ids(serial, meta, error_hw_ids):
            # Transient read/timeout error on this exact physical disk: keep scrape error
            # counted while preserving last known non-transient health/sector alerts.
            if "missing_since" in meta:
                meta.pop("missing_since", None)
                missing_state_changed = True
            if meta.get("uninitialized"):
                uninitialized_total += 1
            all_lines.extend(_cached_standby_lines(meta, standby_value=0))
            continue
        # Track absence duration separately from last active poll so a disk that stays
        # in standby for > TTL days and then vanishes is still reported missing first.
        missing_since = meta.get("missing_since")
        if not isinstance(missing_since, (int, float)):
            meta["missing_since"] = int(ts)
            missing_since = int(ts)
            missing_state_changed = True
        elif ttl_seconds > 0 and (ts - missing_since) > ttl_seconds:
            expired_serials.append(serial)
            continue
        # Otherwise the physical drive disappeared or was replaced by another drive.
        missing_total += 1
        labels = {
            "device": str(meta.get("device", "unknown")),
            "model": str(meta.get("model", "unknown")),
            "serial": serial,
            "protocol": str(meta.get("protocol", "unknown")),
        }
        all_lines.append(f"smartctl_device_missing{format_labels(labels)} 1")

    # Track disks that are already in standby on the first run (or after state loss)
    # without waking them, so they are visibly marked uninitialized and detected if they vanish.
    new_placeholders = False
    for dev_base, obs_hw_ids in standby_observations:
        already_matched = any(
            (
                _serial_matches_hw_ids(k, known[k], obs_hw_ids)
                if obs_hw_ids
                else (known[k].get("uninitialized") and not known[k].get("hw_ids") and known[k].get("device") == dev_base)
            )
            for k in matched_standby_keys
            if k in known
        )
        if already_matched:
            continue
        placeholder_serial = f"standby:{sorted(obs_hw_ids)[0]}" if obs_hw_ids else f"standby-dev:{dev_base}"
        placeholder_labels = {
            "device": dev_base,
            "model": "unknown",
            "serial": placeholder_serial,
            "protocol": "unknown",
        }
        placeholder_lines = [
            f"smartctl_device_missing{format_labels(placeholder_labels)} 0",
            f"smartctl_device_standby{format_labels(placeholder_labels)} 1",
            f"smartctl_device_uninitialized{format_labels(placeholder_labels)} 1",
        ]
        known[placeholder_serial] = {
            **placeholder_labels,
            "hw_ids": sorted(obs_hw_ids),
            "last_seen": int(ts),
            "uninitialized": True,
            "last_metrics": placeholder_lines,
        }
        all_lines.extend(placeholder_lines)
        uninitialized_total += 1
        new_placeholders = True

    for serial in expired_serials:
        known.pop(serial, None)

    state_dirty = bool(
        seen_serials or expired_serials or forget_serials or new_placeholders or missing_state_changed
    )
    rendered = render_prometheus(
        all_lines, len(devices), errors, missing_total, ts, uninitialized_total=uninitialized_total
    )
    return rendered, (known if state_dirty else None)


def collect(
    state_file: str | None = None,
    max_workers: int = 8,
    now: float | None = None,
    missing_ttl_days: int = DEFAULT_MISSING_TTL_DAYS,
    save_state: bool = True,
) -> str | None:
    """Convenience wrapper that collects metrics and optionally persists known-devices state."""
    rendered, updated_known = collect_with_state(
        state_file=state_file,
        max_workers=max_workers,
        now=now,
        missing_ttl_days=missing_ttl_days,
    )
    if rendered is not None and save_state and updated_known is not None:
        save_known_devices(state_file, updated_known)
    return rendered


def write_atomic(output_path: str, content: str, mode: int = 0o644) -> None:
    parent = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent, exist_ok=True)
    # Use `.tmp` (never `.prom`) so node-exporter ignores the file until atomic rename.
    fd, tmp_path = tempfile.mkstemp(prefix=".smartmon.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, output_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export numeric SMART metrics to Prometheus textfile.")
    parser.add_argument(
        "--output",
        default="/var/lib/prometheus-node-exporter/smartmon.prom",
        help="Destination .prom file path (written atomically; '-' prints to stdout without modifying state).",
    )
    parser.add_argument(
        "--state-file",
        default="/var/lib/smartmon-metrics/known-devices.json",
        help="Persistent JSON file tracking previously observed drive serials for missing-disk alerts.",
    )
    parser.add_argument(
        "--missing-ttl-days",
        type=int,
        default=DEFAULT_MISSING_TTL_DAYS,
        help="Prune absent physical disks from state after this many days (0 disables expiry).",
    )
    parser.add_argument(
        "--forget-serial",
        action="append",
        default=[],
        help="Acknowledge and remove a retired drive serial from persistent state.",
    )
    args = parser.parse_args(argv)
    content, updated_known = collect_with_state(
        state_file=args.state_file,
        missing_ttl_days=args.missing_ttl_days,
        forget_serials=set(args.forget_serial),
    )
    if content is None:
        print("smartctl --scan --json failed; preserving previous snapshot", file=sys.stderr)
        return 1
    if args.output == "-":
        sys.stdout.write(content)
    else:
        write_atomic(args.output, content)
        if updated_known is not None:
            save_known_devices(args.state_file, updated_known)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
