#!/usr/bin/env python3
"""Pre-/post-update fleet hardware & systemd heartbeat snapshots and regional delta table.

Stdlib-only Python (zero third-party dependencies). Captures lightweight,
read-only snapshots aligned with ks/os#206 (Heartbeat Metrics):
- Hardware temperatures: CPU/board hwmon & thermal zones, plus disk SMART/NVMe
  temps from `/var/lib/prometheus-node-exporter/smartmon.prom` (with hwmon
  `nvme`/`drivetemp` fallback). Explicitly displays `N/A` rather than fake zeros
  when sensors are absent (e.g., cloud VPS hosts like `mercury`).
- Systemd service totals before and after (`active` and `failed` counts, plus
  newly failed, recovered, or persistent failed unit names).
- OS revision / system profile generation transition (marking staged `boot`
  generations awaiting reboot).

May be imported directly by `ks_cli.update` or invoked as a CLI helper by
consumer updaters (`heartbeat.py capture ...` / `heartbeat.py render ...`).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CANONICAL_REGION_ORDER = ("home", "office", "fleet")
SMART_STALE_SECONDS = 3600
STORE_HASH_RE = re.compile(r"^/nix/store/([0-9a-z]{32})-")
GEN_LINK_RE = re.compile(r"system-(\d+)-link$")
SMART_TEMP_RE = re.compile(
    r'^smartctl_device_temperature_celsius\{([^}]*)\}\s+([+-]?\d+(?:\.\d+)?)\s*$'
)
SMART_TS_RE = re.compile(
    r'^smartctl_scrape_timestamp_seconds(?:\{[^}]*\})?\s+([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*$'
)
LABEL_DEVICE_RE = re.compile(r'device="([^"]+)"')
LABEL_PROTOCOL_RE = re.compile(r'protocol="([^"]+)"')
REVISION_RE = re.compile(r'"revision"\s*:\s*"([0-9a-f]{7,40})"')

# POSIX sh probe: safe regardless of remote login shell (zsh/bash/dash),
# zero Nix invocations, strictly read-only.
REMOTE_PROBE_SH = """sh -c '
cur=$(readlink -f "${KS_CURRENT_SYSTEM_LINK:-/run/current-system}" 2>/dev/null || true)
stg=$(readlink -e "${KS_SYSTEM_PROFILE_LINK:-/nix/var/nix/profiles/system}" 2>/dev/null || true)
stg_link=$(readlink "${KS_SYSTEM_PROFILE_LINK:-/nix/var/nix/profiles/system}" 2>/dev/null || true)
boot=$(readlink -f /run/booted-system 2>/dev/null || true)
printf "CUR=%s\\nSTG=%s\\nSTG_LINK=%s\\nBOOT=%s\\n" "$cur" "$stg" "$stg_link" "$boot"
if [ -r /etc/keystone/operator-fleet.json ]; then
  printf "POLICY_CUR=%s\\n" "$(tr -d "\\n" </etc/keystone/operator-fleet.json 2>/dev/null || true)"
fi
if [ -n "$stg" ] && [ -r "$stg/etc/keystone/operator-fleet.json" ]; then
  printf "POLICY_STG=%s\\n" "$(tr -d "\\n" <"$stg/etc/keystone/operator-fleet.json" 2>/dev/null || true)"
fi
if command -v systemctl >/dev/null 2>&1; then
  act=$(systemctl list-units --type=service --state=active --no-legend --no-pager --plain 2>/dev/null | wc -l | tr -d " ")
  printf "SVC_ACTIVE=%s\\n" "$act"
  systemctl list-units --type=service --state=failed --no-legend --no-pager --plain 2>/dev/null | awk "{if (NF>0) print \\"SVC_FAILED=\\" \\$1}"
fi
for f in /sys/class/hwmon/hwmon*/temp*_input; do
  [ -r "$f" ] || continue
  d=$(dirname "$f")
  name=$(cat "$d/name" 2>/dev/null || true)
  lbl=$(cat "${f%_input}_label" 2>/dev/null || basename "$f")
  val=$(cat "$f" 2>/dev/null || true)
  printf "HWMON=%s|%s|%s\\n" "$name" "$lbl" "$val"
done
for z in /sys/class/thermal/thermal_zone*; do
  [ -r "$z/temp" ] || continue
  zt=$(cat "$z/type" 2>/dev/null || true)
  zv=$(cat "$z/temp" 2>/dev/null || true)
  printf "THERMAL=%s|%s\\n" "$zt" "$zv"
done
if [ -r /var/lib/prometheus-node-exporter/smartmon.prom ]; then
  grep -E "^smartctl_(device_temperature_celsius|scrape_timestamp_seconds)" /var/lib/prometheus-node-exporter/smartmon.prom 2>/dev/null | sed "s/^/SMART=/"
fi
'"""


@dataclass(frozen=True)
class HostHeartbeat:
    host: str
    region: str = "unassigned"
    mode: str = "switch"
    reachable: bool = True
    current_system: str | None = None
    staged_system: str | None = None
    booted_system: str | None = None
    current_revision: str | None = None
    staged_revision: str | None = None
    staged_generation: int | None = None
    cpu_temp_c: float | None = None
    cpu_sensor: str | None = None
    disk_max_temp_c: float | None = None
    disk_temps: dict[str, float] = field(default_factory=dict)
    disk_protocols: dict[str, str] = field(default_factory=dict)
    disk_stale: bool = False
    services_active: int | None = None
    services_failed: int | None = None
    failed_units: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failed_units"] = list(self.failed_units)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HostHeartbeat:
        return cls(
            host=str(data["host"]),
            region=str(data.get("region") or "unassigned"),
            mode=str(data.get("mode") or "switch"),
            reachable=bool(data.get("reachable", True)),
            current_system=data.get("current_system") or None,
            staged_system=data.get("staged_system") or None,
            booted_system=data.get("booted_system") or None,
            current_revision=data.get("current_revision") or None,
            staged_revision=data.get("staged_revision") or None,
            staged_generation=(
                int(data["staged_generation"])
                if data.get("staged_generation") is not None
                else None
            ),
            cpu_temp_c=(
                float(data["cpu_temp_c"]) if data.get("cpu_temp_c") is not None else None
            ),
            cpu_sensor=data.get("cpu_sensor") or None,
            disk_max_temp_c=(
                float(data["disk_max_temp_c"])
                if data.get("disk_max_temp_c") is not None
                else None
            ),
            disk_temps={
                str(k): float(v) for k, v in (data.get("disk_temps") or {}).items()
            },
            disk_protocols={
                str(k): str(v) for k, v in (data.get("disk_protocols") or {}).items()
            },
            disk_stale=bool(data.get("disk_stale", False)),
            services_active=(
                int(data["services_active"])
                if data.get("services_active") is not None
                else None
            ),
            services_failed=(
                int(data["services_failed"])
                if data.get("services_failed") is not None
                else None
            ),
            failed_units=tuple(str(u) for u in (data.get("failed_units") or ())),
        )


def _extract_revision(policy_text: str) -> str | None:
    if not policy_text:
        return None
    m = REVISION_RE.search(policy_text)
    return m.group(1) if m else None


def _short_store_hash(path: str | None) -> str | None:
    if not path:
        return None
    m = STORE_HASH_RE.match(path)
    return m.group(1)[:8] if m else None


def _parse_millideg(raw: str) -> float | None:
    try:
        val = int(raw.strip())
    except ValueError:
        return None
    # Reject unplugged / bogus sentinels (e.g. gigabyte_wmi -55000, uninitialized 0).
    if val < 1000 or val >= 145000:
        return None
    return round(val / 1000.0, 1)


def _select_cpu_temp(
    hwmon_rows: Sequence[tuple[str, str, float]],
    thermal_rows: Sequence[tuple[str, float]],
) -> tuple[float | None, str | None]:
    # Priority 1: Dedicated CPU die/package hwmon drivers.
    preferred: list[tuple[int, float, str]] = []
    for driver, label, temp_c in hwmon_rows:
        drv = driver.lower()
        lbl = label.lower()
        if drv in ("k10temp", "zenpower"):
            prio = 0 if ("tctl" in lbl or "tdie" in lbl) else 1
            preferred.append((prio, temp_c, f"{driver}/{label}"))
        elif drv == "coretemp":
            prio = 0 if "package" in lbl else 1
            preferred.append((prio, temp_c, f"{driver}/{label}"))
        elif drv == "cros_ec" and "cpu" in lbl:
            prio = 0 if "@" in lbl else 1
            preferred.append((prio, temp_c, f"{driver}/{label}"))
        elif drv in ("cpu_thermal", "soc_thermal", "x86_pkg_temp"):
            preferred.append((0, temp_c, f"{driver}/{label}"))
    if preferred:
        best_prio = min(p for p, _, _ in preferred)
        candidates = [(t, s) for p, t, s in preferred if p == best_prio]
        temp_c, sensor = max(candidates, key=lambda x: x[0])
        return temp_c, sensor

    # Priority 2: Dedicated CPU thermal zones (non-ACPI stubs first).
    pkg_zones = [
        (t, zt)
        for zt, t in thermal_rows
        if any(k in zt.lower() for k in ("x86_pkg", "cpu", "soc", "tctl", "core"))
    ]
    if pkg_zones:
        temp_c, sensor = max(pkg_zones, key=lambda x: x[0])
        return temp_c, sensor

    # Priority 3: Any non-disk hwmon sensor (e.g., board / GPU / Wi-Fi).
    non_disk_hwmon = [
        (t, f"{d}/{l}")
        for d, l, t in hwmon_rows
        if d.lower() not in ("nvme", "drivetemp", "acpitz")
    ]
    if non_disk_hwmon:
        temp_c, sensor = max(non_disk_hwmon, key=lambda x: x[0])
        return temp_c, sensor

    # Priority 4: Any valid thermal zone.
    if thermal_rows:
        temp_c, sensor = max(((t, zt) for zt, t in thermal_rows), key=lambda x: x[0])
        return temp_c, sensor

    return None, None


def parse_probe_output(
    raw: str,
    *,
    host: str,
    region: str | None = None,
    mode: str = "switch",
    now_ts: float | None = None,
) -> HostHeartbeat:
    """Parse structured key=value probe output into a HostHeartbeat snapshot."""
    cur: str | None = None
    stg: str | None = None
    stg_link: str = ""
    boot: str | None = None
    cur_rev: str | None = None
    stg_rev: str | None = None
    svc_active: int | None = None
    failed_units: list[str] = []
    hwmon_rows: list[tuple[str, str, float]] = []
    thermal_rows: list[tuple[str, float]] = []
    smart_temps: dict[str, float] = {}
    smart_protocols: dict[str, str] = {}
    smart_timestamps: list[float] = []

    for line in raw.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if key == "CUR" and val:
            cur = val
        elif key == "STG" and val:
            stg = val
        elif key == "STG_LINK" and val:
            stg_link = val
        elif key == "BOOT" and val:
            boot = val
        elif key == "POLICY_CUR":
            cur_rev = _extract_revision(val)
        elif key == "POLICY_STG":
            stg_rev = _extract_revision(val)
        elif key == "SVC_ACTIVE":
            try:
                svc_active = int(val)
            except ValueError:
                pass
        elif key == "SVC_FAILED" and val:
            # Strip bullet prefix if any systemd version emitted one.
            cleaned = val.lstrip("●•* ").strip()
            if cleaned:
                failed_units.append(cleaned)
        elif key == "HWMON":
            parts = val.split("|", 2)
            if len(parts) == 3:
                temp_c = _parse_millideg(parts[2])
                if temp_c is not None:
                    hwmon_rows.append((parts[0].strip(), parts[1].strip(), temp_c))
        elif key == "THERMAL":
            parts = val.split("|", 1)
            if len(parts) == 2:
                temp_c = _parse_millideg(parts[1])
                if temp_c is not None:
                    thermal_rows.append((parts[0].strip(), temp_c))
        elif key == "SMART":
            m_temp = SMART_TEMP_RE.match(val)
            if m_temp:
                labels, raw_t = m_temp.group(1), m_temp.group(2)
                try:
                    t_val = float(raw_t)
                except ValueError:
                    continue
                if 1.0 <= t_val <= 120.0:
                    m_dev = LABEL_DEVICE_RE.search(labels)
                    dev = m_dev.group(1) if m_dev else f"disk{len(smart_temps)}"
                    smart_temps[dev] = round(t_val, 1)
                    m_proto = LABEL_PROTOCOL_RE.search(labels)
                    if m_proto:
                        smart_protocols[dev] = m_proto.group(1).lower()
                continue
            m_ts = SMART_TS_RE.match(val)
            if m_ts:
                try:
                    smart_timestamps.append(float(m_ts.group(1)))
                except ValueError:
                    pass

    gen_num: int | None = None
    if stg_link:
        m_gen = GEN_LINK_RE.search(stg_link)
        if m_gen:
            gen_num = int(m_gen.group(1))

    cpu_temp_c, cpu_sensor = _select_cpu_temp(hwmon_rows, thermal_rows)

    disk_temps = dict(smart_temps)
    disk_protocols = dict(smart_protocols)
    disk_stale = False
    if disk_temps:
        if smart_timestamps:
            ref_now = time.time() if now_ts is None else now_ts
            newest_ts = max(smart_timestamps)
            if newest_ts > 0 and (ref_now - newest_ts) > SMART_STALE_SECONDS:
                disk_stale = True
    else:
        # Fallback to hwmon nvme/drivetemp Composite sensors when smartmon.prom is absent.
        nvme_idx = 0
        for driver, label, temp_c in hwmon_rows:
            drv = driver.lower()
            lbl = label.lower()
            if drv == "nvme" and ("composite" in lbl or lbl == "temp1_input"):
                disk_temps[f"nvme{nvme_idx}"] = temp_c
                disk_protocols[f"nvme{nvme_idx}"] = "nvme"
                nvme_idx += 1
            elif drv == "drivetemp":
                disk_temps[f"drive{nvme_idx}"] = temp_c
                disk_protocols[f"drive{nvme_idx}"] = "ata"
                nvme_idx += 1

    disk_max = max(disk_temps.values()) if disk_temps else None
    deduped_failed = tuple(sorted(set(failed_units)))
    svc_failed = len(deduped_failed) if svc_active is not None else None

    return HostHeartbeat(
        host=host,
        region=(region or "unassigned").strip() or "unassigned",
        mode=mode,
        reachable=True,
        current_system=cur,
        staged_system=stg,
        booted_system=boot,
        current_revision=cur_rev,
        staged_revision=stg_rev,
        staged_generation=gen_num,
        cpu_temp_c=cpu_temp_c,
        cpu_sensor=cpu_sensor,
        disk_max_temp_c=disk_max,
        disk_temps=disk_temps,
        disk_protocols=disk_protocols,
        disk_stale=disk_stale,
        services_active=svc_active,
        services_failed=svc_failed,
        failed_units=deduped_failed,
    )


def probe_local(
    *,
    host: str,
    region: str | None = None,
    mode: str = "switch",
    timeout: int = 10,
) -> HostHeartbeat:
    """Capture a read-only heartbeat snapshot locally in pure Python (zero shell forks)."""
    lines: list[str] = []

    cur_link = os.environ.get("KS_CURRENT_SYSTEM_LINK") or "/run/current-system"
    stg_link_path = os.environ.get("KS_SYSTEM_PROFILE_LINK") or "/nix/var/nix/profiles/system"

    cur = os.path.realpath(cur_link) if os.path.exists(cur_link) else ""
    stg = os.path.realpath(stg_link_path) if os.path.exists(stg_link_path) else ""
    try:
        stg_raw = os.readlink(stg_link_path)
    except OSError:
        stg_raw = ""
    boot = os.path.realpath("/run/booted-system") if os.path.exists("/run/booted-system") else ""
    lines.append(f"CUR={cur}")
    lines.append(f"STG={stg}")
    lines.append(f"STG_LINK={stg_raw}")
    lines.append(f"BOOT={boot}")

    for key, policy_path in (
        ("POLICY_CUR", Path("/etc/keystone/operator-fleet.json")),
        ("POLICY_STG", Path(stg) / "etc/keystone/operator-fleet.json" if stg else None),
    ):
        if policy_path is not None:
            try:
                text = policy_path.read_text(encoding="utf-8", errors="replace").replace("\n", "")
                lines.append(f"{key}={text}")
            except OSError:
                pass

    try:
        res = subprocess.run(
            [
                "systemctl",
                "list-units",
                "--type=service",
                "--state=active,failed",
                "--no-legend",
                "--no-pager",
                "--plain",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode == 0:
            active_count = 0
            for ln in res.stdout.splitlines():
                parts = ln.split()
                if len(parts) < 3:
                    continue
                unit, _load, active_state = parts[0], parts[1], parts[2]
                if active_state == "active":
                    active_count += 1
                elif active_state == "failed":
                    lines.append(f"SVC_FAILED={unit}")
            lines.append(f"SVC_ACTIVE={active_count}")
    except (OSError, subprocess.SubprocessError):
        pass

    hwmon_root = Path("/sys/class/hwmon")
    if hwmon_root.is_dir():
        try:
            for hwdir in sorted(hwmon_root.iterdir()):
                try:
                    drv_name = (hwdir / "name").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    drv_name = ""
                try:
                    temp_files = sorted(hwdir.glob("temp*_input"))
                except OSError:
                    continue
                for tf in temp_files:
                    try:
                        val = tf.read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        continue
                    lbl_path = Path(str(tf).removesuffix("_input") + "_label")
                    try:
                        lbl = lbl_path.read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        lbl = tf.name
                    lines.append(f"HWMON={drv_name}|{lbl}|{val}")
        except OSError:
            pass

    thermal_root = Path("/sys/class/thermal")
    if thermal_root.is_dir():
        try:
            for zdir in sorted(thermal_root.glob("thermal_zone*")):
                try:
                    zv = (zdir / "temp").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                try:
                    zt = (zdir / "type").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    zt = zdir.name
                lines.append(f"THERMAL={zt}|{zv}")
        except OSError:
            pass

    smart_path = Path("/var/lib/prometheus-node-exporter/smartmon.prom")
    try:
        for ln in smart_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("smartctl_device_temperature_celsius") or ln.startswith(
                "smartctl_scrape_timestamp_seconds"
            ):
                lines.append(f"SMART={ln}")
    except OSError:
        pass

    return parse_probe_output("\n".join(lines) + "\n", host=host, region=region, mode=mode)


def probe_remote(
    *,
    host: str,
    target: str,
    ssh_opts: Sequence[str],
    region: str | None = None,
    mode: str = "switch",
    timeout: int = 10,
) -> HostHeartbeat:
    """Capture a read-only heartbeat snapshot from a remote host over SSH."""
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ConnectTimeout=5",
        *ssh_opts,
        target,
        REMOTE_PROBE_SH,
    ]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return HostHeartbeat(
            host=host,
            region=(region or "unassigned").strip() or "unassigned",
            mode=mode,
            reachable=False,
        )
    if res.returncode != 0 and not res.stdout.strip():
        return HostHeartbeat(
            host=host,
            region=(region or "unassigned").strip() or "unassigned",
            mode=mode,
            reachable=False,
        )
    return parse_probe_output(res.stdout, host=host, region=region, mode=mode)


def capture_fleet(
    targets: Sequence[Mapping[str, Any]],
    *,
    local_host: str,
    timeout: int = 10,
    max_workers: int = 8,
) -> dict[str, HostHeartbeat]:
    """Capture heartbeat snapshots across all targeted hosts in parallel."""
    results: dict[str, HostHeartbeat] = {}

    def _one(entry: Mapping[str, Any]) -> tuple[str, HostHeartbeat]:
        host = str(entry["host"])
        region = entry.get("region")
        mode = str(entry.get("mode") or "switch")
        if entry.get("skip"):
            return host, HostHeartbeat(
                host=host,
                region=(str(region).strip() if region else "") or "unassigned",
                mode=mode,
                reachable=False,
            )
        if host == local_host:
            return host, probe_local(host=host, region=region, mode=mode, timeout=timeout)
        target = str(entry.get("target") or host)
        ssh_opts = [str(o) for o in (entry.get("ssh_opts") or ())]
        return host, probe_remote(
            host=host,
            target=target,
            ssh_opts=ssh_opts,
            region=region,
            mode=mode,
            timeout=timeout,
        )

    if len(targets) <= 1:
        for entry in targets:
            h, hb = _one(entry)
            results[h] = hb
        return results

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(max_workers, len(targets))
    ) as pool:
        futures = [pool.submit(_one, entry) for entry in targets]
        for fut in futures:
            h, hb = fut.result()
            results[h] = hb
    return results


def _region_sort_key(region: str) -> tuple[int, str]:
    low = region.lower()
    if low in CANONICAL_REGION_ORDER:
        return (CANONICAL_REGION_ORDER.index(low), low)
    if low == "unassigned":
        return (len(CANONICAL_REGION_ORDER) + 1, low)
    return (len(CANONICAL_REGION_ORDER), low)


def _fmt_temp(val: float | None, *, stale: bool = False, hot: bool = False) -> str:
    if val is None:
        return "N/A"
    rendered = f"{int(round(val))}°C"
    if stale:
        rendered += "~"
    if hot:
        rendered += "!"
    return rendered


def _is_disk_hot(hb: HostHeartbeat | None) -> bool:
    if hb is None or not hb.disk_temps:
        return False
    for dev, temp_c in hb.disk_temps.items():
        proto = hb.disk_protocols.get(dev, "")
        if proto == "nvme" or dev.startswith("nvme"):
            if temp_c > 65.0:
                return True
        else:
            if temp_c > 50.0:
                return True
    return False


def _os_marker(hb: HostHeartbeat | None) -> tuple[str | None, bool]:
    if hb is None or not hb.reachable:
        return None, False
    pending_boot = bool(
        hb.staged_system and hb.current_system and hb.staged_system != hb.current_system
    )
    if hb.mode == "boot":
        if hb.staged_generation is not None:
            return f"gen {hb.staged_generation}", pending_boot
        if hb.staged_revision:
            return hb.staged_revision[:7], pending_boot
        return _short_store_hash(hb.staged_system or hb.current_system), pending_boot
    if hb.current_revision:
        return hb.current_revision[:7], pending_boot
    return _short_store_hash(hb.current_system), pending_boot


def _fmt_os_delta(before: HostHeartbeat | None, after: HostHeartbeat | None) -> tuple[str, bool]:
    b_tag, b_pending = _os_marker(before)
    a_tag, a_pending = _os_marker(after)
    if not b_tag and not a_tag:
        return "N/A", False
    star = "*" if a_pending else ""
    b_sys = before.staged_system if (before and before.mode == "boot") else (before.current_system if before else None)
    a_sys = after.staged_system if (after and after.mode == "boot") else (after.current_system if after else None)
    if b_sys and a_sys and b_sys == a_sys:
        return f"{a_tag or b_tag}{star} (unchanged)", a_pending
    if b_tag == a_tag and b_sys != a_sys and after is not None:
        a_hash = _short_store_hash(a_sys)
        if a_hash:
            return f"{b_tag} → {a_hash}{star}", a_pending
    return f"{b_tag or 'N/A'} → {a_tag or 'N/A'}{star}", a_pending


def _fmt_services_delta(
    before: HostHeartbeat | None, after: HostHeartbeat | None
) -> tuple[str, int, int]:
    def _has_svc(hb: HostHeartbeat | None) -> bool:
        return bool(
            hb is not None
            and hb.reachable
            and hb.services_active is not None
            and hb.services_failed is not None
        )

    def _pair(hb: HostHeartbeat | None) -> str:
        if not _has_svc(hb):
            return "N/A"
        assert hb is not None
        return f"{hb.services_active}/{hb.services_failed}"

    base = f"{_pair(before)} → {_pair(after)}"
    if _has_svc(before) and _has_svc(after):
        assert before is not None and after is not None
        b_set = set(before.failed_units)
        a_set = set(after.failed_units)
        newly_failed = sorted(a_set - b_set)
        recovered = sorted(b_set - a_set)
        notes: list[str] = []
        if newly_failed:
            notes.append("+failed: " + ",".join(newly_failed))
        if recovered:
            notes.append("-recovered: " + ",".join(recovered))
        if not notes and a_set:
            notes.append("failed: " + ",".join(sorted(a_set)))
        if notes:
            return f"{base}  [{'; '.join(notes)}]", len(newly_failed), len(recovered)
        return base, len(newly_failed), len(recovered)
    if _has_svc(after) and after is not None and after.failed_units:
        return f"{base}  [failed: {','.join(sorted(after.failed_units))}]", 0, 0
    return base, 0, 0


def render_heartbeat_delta(
    before_map: Mapping[str, HostHeartbeat],
    after_map: Mapping[str, HostHeartbeat],
    host_order: Sequence[str] | None = None,
) -> str:
    """Render a scannable region-grouped before -> after hardware & heartbeat table."""
    all_hosts: list[str] = []
    seen: set[str] = set()
    for h in (host_order or ()):
        if h not in seen and (h in before_map or h in after_map):
            all_hosts.append(h)
            seen.add(h)
    for h in sorted(set(before_map.keys()) | set(after_map.keys())):
        if h not in seen:
            all_hosts.append(h)
            seen.add(h)

    if not all_hosts:
        return ""

    by_region: dict[str, list[str]] = {}
    for h in all_hosts:
        ref = after_map.get(h) or before_map.get(h)
        region = (ref.region if ref else "unassigned") or "unassigned"
        by_region.setdefault(region, []).append(h)

    rows_by_region: list[tuple[str, list[tuple[str, str, str, str, str, str]]]] = []
    total_before_active = 0
    total_after_active = 0
    total_before_failed = 0
    total_after_failed = 0
    has_before_svc = False
    has_after_svc = False
    total_new_failed = 0
    total_recovered = 0
    any_staged = False
    any_stale = False

    for region in sorted(by_region.keys(), key=_region_sort_key):
        region_rows: list[tuple[str, str, str, str, str, str]] = []
        for h in sorted(by_region[region]):
            b = before_map.get(h)
            a = after_map.get(h)
            ref = a or b
            mode = ref.mode if ref else "switch"
            os_col, staged = _fmt_os_delta(b, a)
            if staged:
                any_staged = True
            cpu_b = _fmt_temp(b.cpu_temp_c if b and b.reachable else None)
            cpu_a = _fmt_temp(a.cpu_temp_c if a and a.reachable else None)
            cpu_col = f"{cpu_b} → {cpu_a}"
            b_stale = bool(b and b.reachable and b.disk_stale)
            a_stale = bool(a and a.reachable and a.disk_stale)
            if b_stale or a_stale:
                any_stale = True
            disk_b = _fmt_temp(
                b.disk_max_temp_c if b and b.reachable else None,
                stale=b_stale,
                hot=_is_disk_hot(b if b and b.reachable else None),
            )
            disk_a = _fmt_temp(
                a.disk_max_temp_c if a and a.reachable else None,
                stale=a_stale,
                hot=_is_disk_hot(a if a and a.reachable else None),
            )
            disk_col = f"{disk_b} → {disk_a}"
            svc_col, new_f, rec_f = _fmt_services_delta(b, a)
            total_new_failed += new_f
            total_recovered += rec_f
            if b and b.reachable and b.services_active is not None and b.services_failed is not None:
                total_before_active += b.services_active
                total_before_failed += b.services_failed
                has_before_svc = True
            if a and a.reachable and a.services_active is not None and a.services_failed is not None:
                total_after_active += a.services_active
                total_after_failed += a.services_failed
                has_after_svc = True
            region_rows.append((h, mode, os_col, cpu_col, disk_col, svc_col))
        rows_by_region.append((region, region_rows))

    headers = ("Host", "Mode", "OS (before → after)", "CPU Temp", "Disk Max", "Services (act/fail)")
    widths = [len(h) for h in headers]
    for _, r_rows in rows_by_region:
        for row in r_rows:
            for idx in range(5):
                widths[idx] = max(widths[idx], len(row[idx]))

    line_width = max(78, sum(widths[:5]) + len(headers[5]) + 12)
    rule = "─" * min(line_width, 108)
    lines: list[str] = ["", "Fleet Heartbeat Delta (before → after)", rule]

    for idx, (region, r_rows) in enumerate(rows_by_region):
        if idx > 0:
            lines.append("")
        lines.append(f"Region: {region}")
        hdr = (
            f"  {headers[0]:<{widths[0]}}  {headers[1]:<{widths[1]}}  "
            f"{headers[2]:<{widths[2]}}  {headers[3]:<{widths[3]}}  "
            f"{headers[4]:<{widths[4]}}  {headers[5]}"
        )
        lines.append(hdr)
        for row in r_rows:
            lines.append(
                f"  {row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  "
                f"{row[2]:<{widths[2]}}  {row[3]:<{widths[3]}}  "
                f"{row[4]:<{widths[4]}}  {row[5]}"
            )

    lines.append(rule)
    act_str = (
        f"{total_before_active if has_before_svc else 'N/A'} → "
        f"{total_after_active if has_after_svc else 'N/A'}"
    )
    fail_str = (
        f"{total_before_failed if has_before_svc else 'N/A'} → "
        f"{total_after_failed if has_after_svc else 'N/A'}"
    )
    footer = (
        f"Totals: {len(all_hosts)} host{'s' if len(all_hosts) != 1 else ''} · "
        f"active {act_str} · failed {fail_str} "
        f"(new: {total_new_failed}, recovered: {total_recovered})"
    )
    footnotes: list[str] = []
    if any_staged:
        footnotes.append("* staged for next boot")
    if any_stale:
        footnotes.append("~ stale SMART reading")
    if footnotes:
        footer += " · " + ", ".join(footnotes)
    lines.append(footer)
    return "\n".join(lines) + "\n"


def _cmd_capture(args: argparse.Namespace) -> int:
    targets = json.loads(Path(args.targets_json).read_text(encoding="utf-8"))
    snaps = capture_fleet(targets, local_host=args.local_host, timeout=args.timeout)
    payload = {h: hb.to_dict() for h, hb in snaps.items()}
    Path(args.out).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    before_raw = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after_raw = json.loads(Path(args.after).read_text(encoding="utf-8"))
    before = {h: HostHeartbeat.from_dict(v) for h, v in before_raw.items()}
    after = {h: HostHeartbeat.from_dict(v) for h, v in after_raw.items()}
    order = [h for h in (args.hosts.split(",") if args.hosts else []) if h]
    table = render_heartbeat_delta(before, after, host_order=order)
    if table:
        sys.stdout.write(table)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture and render fleet heartbeat deltas.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cap = sub.add_parser("capture")
    p_cap.add_argument("--targets-json", required=True)
    p_cap.add_argument("--local-host", required=True)
    p_cap.add_argument("--out", required=True)
    p_cap.add_argument("--timeout", type=int, default=10)
    p_cap.set_defaults(func=_cmd_capture)

    p_ren = sub.add_parser("render")
    p_ren.add_argument("--before", required=True)
    p_ren.add_argument("--after", required=True)
    p_ren.add_argument("--hosts", default="")
    p_ren.set_defaults(func=_cmd_render)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
