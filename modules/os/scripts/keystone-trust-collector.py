#!/usr/bin/env python3
"""Keystone OS host-agnostic trust posture collector and journal audit emitter.

Collects observed TPM2, Secure Boot, LUKS2 credstore keyslot/PCR/PIN posture,
and tailscaled --encrypt-state status. Writes Prometheus textfile metrics
atomically (0644) and emits change-only + weekly snapshot JSON audit events
to journald (SyslogIdentifier=keystone-trust-audit) without leaking serials,
UUIDs, fingerprints, or PCR hashes.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

EFI_GLOBAL_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
SLOT_TYPES = ("tpm2", "fido2", "recovery", "passphrase", "other")
TOKEN_TYPE_MAP = {
    "systemd-tpm2": "tpm2",
    "systemd-fido2": "fido2",
    "systemd-recovery": "recovery",
}
WEEKLY_SNAPSHOT_SECONDS = 7 * 86400


def _prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _empty_volume(present: int, probe_ok: int) -> dict[str, Any]:
    return {
        "present": present,
        "probe_ok": probe_ok,
        "slots": {slot_type: 0 for slot_type in SLOT_TYPES},
        "fido2_token_ids": [],
        "tpm_pcr_mask": 0,
        "tpm_pin_required": 0,
    }


def atomic_write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def detect_tpm2_present(sys_tpm_dir: Path, dev_tpmrm: Path) -> int:
    for entry in sorted(sys_tpm_dir.glob("tpm*")):
        try:
            if (entry / "tpm_version_major").read_text(encoding="utf-8").strip() == "2":
                return 1
        except OSError:
            continue
    return 1 if dev_tpmrm.exists() else 0


def detect_pcr15_extended(sys_tpm_dir: Path) -> int:
    for entry in sorted(sys_tpm_dir.glob("tpm*")):
        try:
            digest = (entry / "pcr-sha256" / "15").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest) and digest != "0" * 64:
            return 1
    return 0


def read_efivar_bool(efivars_dir: Path, name: str) -> int:
    try:
        raw = (efivars_dir / f"{name}-{EFI_GLOBAL_GUID}").read_bytes()
    except OSError:
        return 0
    # efivarfs format: 4-byte attributes header followed by payload bytes.
    return 1 if len(raw) >= 5 and raw[4] == 1 else 0


def detect_tailscale_encrypt_state(systemctl_bin: str, proc_dir: Path) -> int:
    try:
        res = subprocess.run(
            [systemctl_bin, "show", "-p", "MainPID", "--value", "tailscaled.service"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if res.returncode != 0:
        return 0

    main_pid = res.stdout.strip()
    if not main_pid.isdigit() or int(main_pid) <= 0:
        return 0

    try:
        raw = (proc_dir / main_pid / "cmdline").read_bytes()
    except OSError:
        return 0

    argv = [arg for arg in raw.decode("utf-8", errors="ignore").split("\0") if arg]
    return 1 if any(a in ("--encrypt-state", "--encrypt-state=true") for a in argv) else 0


def parse_luks2_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    raw_keyslots = metadata.get("keyslots") or {}
    active_keyslots = {
        str(slot_id)
        for slot_id, slot in raw_keyslots.items()
        if isinstance(slot, dict) and slot.get("type", "luks2") == "luks2"
    }
    tokens = metadata.get("tokens") or {}

    slot_to_type: dict[str, str] = {}
    active_tpm_tokens: list[dict[str, Any]] = []
    fido2_token_ids: set[int] = set()

    for token_id, token in tokens.items():
        if not isinstance(token, dict):
            continue
        bound_slots = [str(s) for s in (token.get("keyslots") or []) if str(s) in active_keyslots]
        if not bound_slots:
            continue

        raw_type = str(token.get("type", ""))
        mapped = TOKEN_TYPE_MAP.get(raw_type, "other")
        for slot_key in bound_slots:
            if slot_key not in slot_to_type or slot_to_type[slot_key] == "other":
                slot_to_type[slot_key] = mapped

        if raw_type == "systemd-tpm2":
            active_tpm_tokens.append(token)
        elif raw_type == "systemd-fido2" and str(token_id).isdigit():
            fido2_token_ids.add(int(token_id))

    counts = {slot_type: 0 for slot_type in SLOT_TYPES}
    for slot_id in active_keyslots:
        counts[slot_to_type.get(slot_id, "passphrase")] += 1

    # Evaluate weakest policy across all active systemd-tpm2 tokens so a single
    # strong token cannot mask a weaker PIN-less or lower-PCR unlock path.
    tpm_pcr_mask = 0
    tpm_pin_required = 0
    if active_tpm_tokens:
        token_masks: list[int] = []
        for token in active_tpm_tokens:
            mask = 0
            for pcr in token.get("tpm2-pcrs") or []:
                try:
                    pcr_int = int(pcr)
                except (TypeError, ValueError):
                    continue
                if 0 <= pcr_int <= 23:
                    mask |= 1 << pcr_int
            token_masks.append(mask)
        tpm_pcr_mask = token_masks[0]
        for mask in token_masks[1:]:
            tpm_pcr_mask &= mask
        tpm_pin_required = 1 if all(t.get("tpm2-pin") is True for t in active_tpm_tokens) else 0

    return {
        "slots": counts,
        "fido2_token_ids": sorted(fido2_token_ids),
        "tpm_pcr_mask": tpm_pcr_mask,
        "tpm_pin_required": tpm_pin_required,
    }


def inspect_luks_volume(device: str, cryptsetup_bin: str) -> tuple[dict[str, Any], bool]:
    if not Path(device).exists():
        return _empty_volume(present=0, probe_ok=0), True

    try:
        res = subprocess.run(
            [cryptsetup_bin, "luksDump", "--dump-json-metadata", device],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0:
            return _empty_volume(present=1, probe_ok=0), False
        metadata = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return _empty_volume(present=1, probe_ok=0), False

    parsed = parse_luks2_metadata(metadata)
    parsed["present"] = 1
    parsed["probe_ok"] = 1
    return parsed, True


def render_prometheus(posture: dict[str, Any], success: int, timestamp: int) -> str:
    scalars = [
        ("keystone_trust_collector_success", "Whether the last keystone-trust-collector run succeeded (1=ok, 0=error).", success),
        ("keystone_trust_collector_timestamp_seconds", "Unix timestamp of the last keystone-trust-collector run.", timestamp),
        ("keystone_trust_tpm2_present", "Whether a TPM 2.0 device is present on the host (1=yes, 0=no).", posture["tpm2_present"]),
        ("keystone_trust_pcr15_extended", "Whether SHA-256 PCR 15 is non-zero (extended by initrd LUKS unlock).", posture["pcr15_extended"]),
        ("keystone_trust_secure_boot_enabled", "Whether UEFI Secure Boot is enabled (1=yes, 0=no).", posture["secure_boot_enabled"]),
        ("keystone_trust_setup_mode", "Whether UEFI firmware is in Setup Mode (1=yes, 0=no).", posture["setup_mode"]),
        ("keystone_trust_tailscale_encrypt_state_observed", "Whether running tailscaled has --encrypt-state enabled (1=yes, 0=no).", posture["tailscale_encrypt_state"]),
    ]

    lines: list[str] = []
    for metric, help_text, value in scalars:
        lines.extend([f"# HELP {metric} {help_text}", f"# TYPE {metric} gauge", f"{metric} {value}"])

    volumes = sorted(posture["volumes"].items())
    present_vols = [(n, d) for n, d in volumes if d["present"] == 1]
    probed_vols = [(n, d) for n, d in present_vols if d["probe_ok"] == 1]

    if volumes:
        lines.extend([
            "# HELP keystone_trust_luks_volume_present Whether the declared LUKS2 credstore volume is currently attached (1=yes, 0=no).",
            "# TYPE keystone_trust_luks_volume_present gauge",
        ])
        for name, data in volumes:
            lines.append(f'keystone_trust_luks_volume_present{{volume="{_prom_escape(name)}"}} {data["present"]}')

    if present_vols:
        lines.extend([
            "# HELP keystone_trust_luks_probe_ok Whether cryptsetup luksDump succeeded on the attached LUKS2 volume (1=ok, 0=error).",
            "# TYPE keystone_trust_luks_probe_ok gauge",
        ])
        for name, data in present_vols:
            lines.append(f'keystone_trust_luks_probe_ok{{volume="{_prom_escape(name)}"}} {data["probe_ok"]}')

    if probed_vols:
        lines.extend([
            "# HELP keystone_trust_luks_slots Observed LUKS2 active keyslot count by token/slot classification.",
            "# TYPE keystone_trust_luks_slots gauge",
        ])
        for name, data in probed_vols:
            v = _prom_escape(name)
            for slot_type in SLOT_TYPES:
                lines.append(f'keystone_trust_luks_slots{{volume="{v}",type="{slot_type}"}} {data["slots"][slot_type]}')

        for metric, help_text, field in (
            ("keystone_trust_luks_tpm_pcr_mask", "Weakest common PCR bitmask across active systemd-tpm2 tokens on the LUKS2 volume.", "tpm_pcr_mask"),
            ("keystone_trust_luks_tpm_pin_required", "Whether all active systemd-tpm2 tokens on the LUKS2 volume require a PIN (1=yes, 0=no).", "tpm_pin_required"),
        ):
            lines.extend([f"# HELP {metric} {help_text}", f"# TYPE {metric} gauge"])
            for name, data in probed_vols:
                lines.append(f'{metric}{{volume="{_prom_escape(name)}"}} {data[field]}')

    return "\n".join(lines) + "\n"


def diff_postures(previous: dict[str, Any] | None, current: dict[str, Any]) -> list[str]:
    if previous is None:
        return []
    changed: list[str] = []
    for key, val in current.items():
        if key == "volumes":
            prev_vols = previous.get("volumes") or {}
            for vol_name in sorted(set(prev_vols.keys()) | set(val.keys())):
                if prev_vols.get(vol_name) != val.get(vol_name):
                    changed.append(f"volume:{vol_name}")
        elif previous.get(key) != val:
            changed.append(key)
    return changed


def _emit_journal(line: str, systemd_cat_bin: str | None) -> bool:
    if not systemd_cat_bin:
        print(line)
        return True
    try:
        res = subprocess.run(
            [systemd_cat_bin, "-t", "keystone-trust-audit", "-p", "info"],
            input=line + "\n",
            text=True,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def emit_audit_if_needed(
    posture: dict[str, Any],
    state_file: Path,
    now: int,
    systemd_cat_bin: str | None = None,
    emit_fn: Callable[[str], bool | None] | None = None,
) -> str | None:
    prev_state: dict[str, Any] | None = None
    if state_file.is_file():
        try:
            prev_state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev_state = None

    event: str | None = None
    changed_fields: list[str] = []
    if prev_state is None:
        event = "initial"
    elif prev_state.get("posture") != posture:
        event = "change"
        changed_fields = diff_postures(prev_state.get("posture"), posture)
    elif now - int(prev_state.get("last_emitted_epoch", 0)) >= WEEKLY_SNAPSHOT_SECONDS:
        event = "snapshot"

    if event is None:
        return None

    record = {
        "schema": "keystone.trust.audit.v1",
        "event": event,
        "timestamp": now,
        "changed_fields": changed_fields,
        "posture": posture,
    }
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))

    delivered = (
        emit_fn(line) is not False
        if emit_fn is not None
        else _emit_journal(line, systemd_cat_bin)
    )
    if not delivered:
        return None

    new_state = {
        "last_emitted_epoch": now,
        "posture": posture,
    }
    atomic_write(state_file, json.dumps(new_state, indent=2, sort_keys=True) + "\n", mode=0o644)
    return event


def write_legacy_status_files(
    primary_device: str | None,
    primary_vol: dict[str, Any] | None,
    state_dir: Path,
    now_iso: str,
) -> None:
    if primary_device is None or primary_vol is None or primary_vol.get("probe_ok") != 1:
        return
    tpm_enrolled = primary_vol["slots"]["tpm2"] > 0
    fido2_enrolled = primary_vol["slots"]["fido2"] > 0
    marker_file = state_dir / "tpm-enrollment-complete"
    status_file = state_dir / "disk-unlock-status.json"

    if tpm_enrolled:
        atomic_write(
            marker_file,
            f"TPM enrollment verified: {now_iso}\nDevice: {primary_device}\n",
            mode=0o644,
        )
    else:
        try:
            marker_file.unlink()
        except FileNotFoundError:
            pass

    payload = {
        "checked_at": now_iso,
        "device": primary_device,
        "tpm_enrolled": tpm_enrolled,
        "fido2_enrolled": fido2_enrolled,
        "fido2_token_ids": primary_vol.get("fido2_token_ids", []),
    }
    atomic_write(status_file, json.dumps(payload, indent=2) + "\n", mode=0o644)


def run_collector(
    volumes: list[dict[str, Any]],
    output_prom: Path,
    state_dir: Path,
    cryptsetup_bin: str = "cryptsetup",
    systemctl_bin: str = "systemctl",
    systemd_cat_bin: str | None = "systemd-cat",
    sys_tpm_dir: Path = Path("/sys/class/tpm"),
    dev_tpmrm: Path = Path("/dev/tpmrm0"),
    efivars_dir: Path = Path("/sys/firmware/efi/efivars"),
    proc_dir: Path = Path("/proc"),
    now: int | None = None,
    emit_fn: Callable[[str], bool | None] | None = None,
) -> int:
    ts = int(time.time()) if now is None else now
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    overall_ok = True
    vol_results: dict[str, dict[str, Any]] = {}
    primary_device: str | None = None
    primary_vol: dict[str, Any] | None = None

    for vol in volumes:
        name = str(vol["name"])
        device = str(vol["device"])
        is_primary = bool(vol.get("primary", False))
        optional = bool(vol.get("optional", False))

        data, ok = inspect_luks_volume(device, cryptsetup_bin=cryptsetup_bin)
        vol_results[name] = data
        if not ok or (not optional and data["present"] == 0):
            overall_ok = False
        if is_primary:
            primary_device = device
            primary_vol = data

    posture = {
        "tpm2_present": detect_tpm2_present(sys_tpm_dir, dev_tpmrm),
        "pcr15_extended": detect_pcr15_extended(sys_tpm_dir),
        "secure_boot_enabled": read_efivar_bool(efivars_dir, "SecureBoot"),
        "setup_mode": read_efivar_bool(efivars_dir, "SetupMode"),
        "tailscale_encrypt_state": detect_tailscale_encrypt_state(systemctl_bin, proc_dir),
        "volumes": vol_results,
    }

    success_flag = 1 if overall_ok else 0
    prom_text = render_prometheus(posture, success=success_flag, timestamp=ts)
    atomic_write(output_prom, prom_text, mode=0o644)

    write_legacy_status_files(primary_device, primary_vol, state_dir, now_iso)
    if overall_ok:
        emit_audit_if_needed(
            posture=posture,
            state_file=state_dir / "trust-audit-state.json",
            now=ts,
            systemd_cat_bin=systemd_cat_bin,
            emit_fn=emit_fn,
        )
    return 0 if overall_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Keystone OS trust posture collector")
    parser.add_argument("--volumes-file", type=Path, required=True)
    parser.add_argument("--output-prom", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/keystone"))
    parser.add_argument("--cryptsetup-bin", default="cryptsetup")
    parser.add_argument("--systemctl-bin", default="systemctl")
    parser.add_argument("--systemd-cat-bin", default="systemd-cat")
    args = parser.parse_args()

    volumes = json.loads(args.volumes_file.read_text(encoding="utf-8"))
    return run_collector(
        volumes=volumes,
        output_prom=args.output_prom,
        state_dir=args.state_dir,
        cryptsetup_bin=args.cryptsetup_bin,
        systemctl_bin=args.systemctl_bin,
        systemd_cat_bin=args.systemd_cat_bin,
    )


if __name__ == "__main__":
    raise SystemExit(main())
