#!/usr/bin/env python3
"""Keystone OS Guided Onboarding: Per-Host Recovery Key + Secure Boot + TPM 2.0.

Deterministic, idempotent state-machine flow:
  1. Per-host LUKS2 recovery key (printable/QR card + confirmation)
  2. UEFI Secure Boot (lanzaboote / sbctl) verification & firmware enrollment
  3. TPM 2.0 auto-unlock enrollment with explicit PCR & PIN policy

Exit codes:
  0  - Onboarding complete (or --status succeeded)
  75 - Secure Boot keys enrolled; reboot required before TPM 2.0 binding
  *  - Error / unmet prerequisite
"""

import argparse
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CFG = {
    "device": "@credstoreDevice@",
    "pcrs": "@tpmPCRs@",
    "require_pin": "@requirePin@" == "true",
    "cryptsetup": "@cryptsetup@",
    "cryptenroll": "@systemd_cryptenroll@",
    "sbctl": "@sbctl@",
    "sbverify": "@sbverify@",
    "qrencode": "@qrencode@",
    "systemctl": "@systemctl@",
    "trust_collector": "@trustCollector@",
    "secure_boot_helper": "@secureBootHelper@",
}

RECOVERY_RE = re.compile(r"\b([a-z]{8}(?:-[a-z]{8}){7})\b")
EFI_DIR = Path("/sys/firmware/efi/efivars")
SBCTL_CERT = Path("/var/lib/sbctl/keys/db/db.pem")


def load_module(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_pcr_spec(spec: str) -> list[int]:
    parts = [p.strip() for p in re.split(r"[+,]", spec) if p.strip()]
    pcrs = []
    for p in parts:
        if not p.isdigit() or not (0 <= int(p) <= 23):
            raise SystemExit(f"[ERROR] Invalid PCR value in '{spec}': {p}")
        pcrs.append(int(p))
    if not pcrs:
        raise SystemExit("[ERROR] --pcrs must specify at least one PCR (0-23)")
    return sorted(set(pcrs))


def mask_to_pcrs(mask: int) -> list[int]:
    return [i for i in range(24) if mask & (1 << i)]


def inspect_state(collector, device: str, target_pcrs: list[int], target_pin: bool) -> dict:
    uefi = EFI_DIR.is_dir()
    setup_mode = bool(collector.read_efivar_bool(EFI_DIR, "SetupMode")) if uefi else False
    secure_boot = bool(collector.read_efivar_bool(EFI_DIR, "SecureBoot")) if uefi else False
    sb_enforced = uefi and secure_boot and not setup_mode
    tpm2_present = bool(collector.detect_tpm2_present(Path("/sys/class/tpm"), Path("/dev/tpmrm0")))

    vol = collector.inspect_luks_volume(device, CFG["cryptsetup"])
    luks_readable = bool(vol["probe_ok"])
    slots = vol["slots"]
    has_recovery = slots["recovery"] > 0
    has_tpm2 = slots["tpm2"] > 0
    tpm2_pcrs = mask_to_pcrs(vol["tpm_pcr_mask"]) if has_tpm2 else []
    tpm2_pin = bool(vol["tpm_pin_required"]) if has_tpm2 else False

    target_mask = sum(1 << p for p in target_pcrs)
    policy_matches = (
        has_tpm2
        and (vol["tpm_pcr_mask"] & target_mask) == target_mask
        and (not target_pin or tpm2_pin)
    )

    if not luks_readable:
        next_step = "unknown-requires-root"
    elif not has_recovery:
        next_step = "enroll-recovery-key"
    elif not sb_enforced:
        next_step = "enroll-secure-boot" if setup_mode else "enable-setup-mode-in-firmware"
    elif not has_tpm2 or not policy_matches:
        next_step = "enroll-tpm2"
    else:
        next_step = "complete"

    return {
        "uefi": uefi,
        "setupMode": setup_mode,
        "secureBootEnforced": sb_enforced,
        "tpm2Present": tpm2_present,
        "device": device,
        "deviceExists": bool(vol["present"]),
        "luksReadable": luks_readable,
        "hasRecoveryKey": has_recovery,
        "hasTpm2": has_tpm2,
        "tpm2Pin": tpm2_pin,
        "tpm2Pcrs": tpm2_pcrs,
        "tpm2PolicyMatches": policy_matches,
        "declaredPcrs": "+".join(map(str, target_pcrs)),
        "declaredPin": target_pin,
        "passwordSlotCount": slots["passphrase"],
        "nextStep": next_step,
    }


def refresh_trust_collector() -> None:
    if os.geteuid() == 0 and Path("/run/systemd/system").is_dir():
        res = subprocess.run(
            [CFG["systemctl"], "restart", "keystone-trust-collector.service"],
            check=False,
        )
        if res.returncode != 0:
            print(
                "warning: enrollment succeeded, but keystone-trust-collector.service failed to refresh",
                file=sys.stderr,
            )


def write_secret_exclusive(path: Path, secret: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise SystemExit(f"[ERROR] Refusing to overwrite existing file: {path}")
    except OSError as exc:
        raise SystemExit(f"[ERROR] Cannot create secret file {path}: {exc}")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secret)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        path.unlink(missing_ok=True)
        raise


def print_recovery_card(device: str, key: str) -> None:
    tty_path = Path("/dev/tty")
    with tty_path.open("w", encoding="utf-8") as out:
        out.write("\n=== KEYSTONE PER-HOST DISK RECOVERY KEY (PRINT / SAVE) ===\n")
        out.write(f"Host:      {socket.gethostname()}\n")
        out.write(f"Device:    {device}\n")
        out.write(f"Generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n\n")
        out.write(f"  {key}\n\n")
        out.write("Store offline (password manager, printed paper, or QR scan).\n")
        out.write("Do NOT store this key on this encrypted disk.\n")
        if Path(CFG["qrencode"]).is_file():
            qr = subprocess.run(
                [CFG["qrencode"], "-t", "UTF8", "-m", "2"],
                input=key,
                text=True,
                capture_output=True,
                check=False,
            )
            if qr.returncode == 0 and qr.stdout:
                out.write("\nScan QR code to save offline:\n")
                out.write(qr.stdout)
        out.write("\n")


def test_passphrase(device: str, key_file: Path) -> bool:
    res = subprocess.run(
        [CFG["cryptsetup"], "open", "--test-passphrase", "--key-file", str(key_file), device],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def active_recovery_slot_ids(device: str) -> list[str]:
    res = subprocess.run(
        [CFG["cryptsetup"], "luksDump", "--dump-json-metadata", device],
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(res.stdout)
    active = {str(k) for k, v in (meta.get("keyslots") or {}).items() if v.get("type", "luks2") == "luks2"}
    slots = []
    for tok in (meta.get("tokens") or {}).values():
        if tok.get("type") == "systemd-recovery":
            slots.extend(str(s) for s in (tok.get("keyslots") or []) if str(s) in active)
    return sorted(set(slots))


def verify_boot_signed(sb_helper) -> bool:
    if not SBCTL_CERT.is_file():
        return False
    env_path = f"{Path(CFG['sbverify']).parent}:{os.environ.get('PATH', '')}"
    orig_path = os.environ.get("PATH", "")
    os.environ["PATH"] = env_path
    try:
        sb_helper.verify_boot_artifacts(Path("/boot"), SBCTL_CERT)
        return True
    except Exception:
        return False
    finally:
        os.environ["PATH"] = orig_path


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="keystone-onboard",
        description="Guided Keystone OS onboarding: per-host recovery key, UEFI Secure Boot, and TPM 2.0.",
    )
    parser.add_argument("--status", action="store_true", help="Show onboarding status and exit")
    parser.add_argument("--json", action="store_true", help="Output JSON (requires --status)")
    parser.add_argument("--re-enroll", action="store_true", help="Re-bind TPM 2.0 to current verified PCR baseline")
    parser.add_argument("--rotate-recovery", action="store_true", help="Generate a fresh recovery key and revoke old recovery slots")
    parser.add_argument("--wipe-bootstrap-password", action="store_true", help="Wipe raw password slot(s) after verifying a new recovery key during initial onboarding")
    parser.add_argument("--pcrs", default=CFG["pcrs"], help=f"TPM2 PCR spec (default: {CFG['pcrs']})")
    parser.add_argument("--pin", action="store_true", default=CFG["require_pin"], help="Require TPM2 PIN on unlock")
    parser.add_argument("--allow-pin-downgrade", action="store_true", help="Allow replacing a PIN-protected TPM2 token without --pin")
    parser.add_argument("--device", default=CFG["device"], help=f"LUKS2 device (default: {CFG['device']})")
    parser.add_argument("--unlock-key-file", type=Path, help="Existing LUKS passphrase/recovery key file")
    parser.add_argument("--save-recovery-key", type=Path, help="Save newly generated recovery key to a new 0600 file")
    parser.add_argument("--non-interactive", action="store_true", help="Run without TTY prompts (requires --unlock-key-file and --save-recovery-key when generating)")
    args = parser.parse_args()

    if args.json and not args.status:
        raise SystemExit("[ERROR] --json requires --status")

    target_pcrs = parse_pcr_spec(args.pcrs)
    pcr_spec = "+".join(map(str, target_pcrs))
    collector = load_module(CFG["trust_collector"], "keystone_trust_collector")
    state = inspect_state(collector, args.device, target_pcrs, args.pin)

    if args.status:
        if args.json:
            print(json.dumps(state))
        else:
            print("=== Keystone OS Onboarding Status ===")
            print(f"  UEFI:                 {state['uefi']}")
            print(f"  Secure Boot enforced: {state['secureBootEnforced']} (SetupMode: {state['setupMode']})")
            print(f"  TPM 2.0 present:      {state['tpm2Present']}")
            print(f"  LUKS2 device:         {state['device']}")
            if not state["luksReadable"]:
                print("  LUKS2 slots:          unknown (run with sudo)")
                return 1
            print(f"  Recovery key slot:    {state['hasRecoveryKey']}")
            print(f"  TPM 2.0 slot:         {state['hasTpm2']} (enrolled PCRs: {state['tpm2Pcrs']}, declared: {pcr_spec}, pin: {state['tpm2Pin']})")
            print(f"  Raw password slots:   {state['passwordSlotCount']}")
            print(f"  Next step:            {state['nextStep']}")
        return 0 if state["luksReadable"] else 1

    if os.geteuid() != 0:
        raise SystemExit("[ERROR] keystone-onboard requires root (run with sudo)")
    if not state["deviceExists"] or not state["luksReadable"]:
        raise SystemExit(f"[ERROR] Unable to inspect LUKS2 metadata on {args.device}")
    if args.unlock_key_file and not args.unlock_key_file.is_file():
        raise SystemExit(f"[ERROR] --unlock-key-file not readable: {args.unlock_key_file}")

    mutated = False
    active_key_file = args.unlock_key_file

    tmp_root = "/run" if os.access("/run", os.W_OK) else "/dev/shm"
    with tempfile.TemporaryDirectory(prefix="keystone-onboard-", dir=tmp_root) as tmpdir:
        tmp_path = Path(tmpdir)
        os.chmod(tmp_path, 0o700)

        # Phase 1: Per-host LUKS2 Recovery Key
        need_recovery = (not state["hasRecoveryKey"]) or args.rotate_recovery
        if need_recovery:
            if args.non_interactive:
                if not active_key_file:
                    raise SystemExit("[ERROR] --non-interactive requires --unlock-key-file to enroll a recovery key")
                if not args.save_recovery_key:
                    raise SystemExit("[ERROR] --non-interactive requires --save-recovery-key so the generated key cannot be lost")
            elif not sys.stdin.isatty() or not Path("/dev/tty").exists():
                raise SystemExit("[ERROR] Interactive confirmation requires a TTY (or pass --non-interactive --save-recovery-key PATH)")
            if args.save_recovery_key and (args.save_recovery_key.exists() or args.save_recovery_key.is_symlink()):
                raise SystemExit(f"[ERROR] Refusing to overwrite existing file or symlink: {args.save_recovery_key}")

            old_recovery_slots = active_recovery_slot_ids(args.device) if args.rotate_recovery else []
            cmd = [CFG["cryptenroll"], args.device, "--recovery-key"]
            if active_key_file:
                cmd.append(f"--unlock-key-file={active_key_file}")

            print("[Step 1/3] Enrolling per-host LUKS2 recovery key...")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=False)
            if proc.returncode != 0:
                raise SystemExit("[ERROR] Failed to enroll LUKS2 recovery key")
            match = RECOVERY_RE.search(proc.stdout)
            if not match:
                raise SystemExit("[ERROR] Could not parse recovery key from systemd-cryptenroll output")
            recovery_key = match.group(1)
            mutated = True

            if args.save_recovery_key:
                write_secret_exclusive(args.save_recovery_key, recovery_key)
                verified_file = args.save_recovery_key
            else:
                verified_file = tmp_path / "recovery.key"
                write_secret_exclusive(verified_file, recovery_key)

            if not test_passphrase(args.device, verified_file):
                raise SystemExit("[ERROR] Saved recovery key failed LUKS2 verification check")

            if not args.non_interactive:
                print_recovery_card(args.device, recovery_key)
                blocks = recovery_key.split("-")
                expected = f"{blocks[0]}-{blocks[-1]}"
                with Path("/dev/tty").open("r+", encoding="utf-8") as tty:
                    while True:
                        tty.write("Confirm you saved this key by entering FIRST_BLOCK-LAST_BLOCK: ")
                        tty.flush()
                        entered = tty.readline().strip()
                        if entered == expected:
                            print("[OK] Recovery key confirmed.")
                            break
                        tty.write("[!] Does not match. Check your backup/QR scan and try again.\n")
            else:
                print(f"[OK] Recovery key generated, saved to {args.save_recovery_key}, and verified.")

            if args.rotate_recovery and old_recovery_slots:
                for slot_id in old_recovery_slots:
                    subprocess.run(
                        [CFG["cryptsetup"], "luksKillSlot", "--key-file", str(verified_file), args.device, slot_id],
                        check=True,
                    )
                print(f"[OK] Revoked {len(old_recovery_slots)} previous recovery slot(s).")

            # Only wipe raw bootstrap password slots during initial onboarding when explicitly requested.
            if args.wipe_bootstrap_password and not state["hasRecoveryKey"] and state["passwordSlotCount"] > 0:
                subprocess.run(
                    [CFG["cryptenroll"], args.device, "--wipe-slot=password", f"--unlock-key-file={verified_file}"],
                    check=True,
                )
                print("[OK] Removed temporary bootstrap password slot; per-host recovery key is active.")

            active_key_file = verified_file
        else:
            print("[Step 1/3] Per-host LUKS2 recovery key already enrolled.")

        # Phase 2: UEFI Secure Boot (lanzaboote / sbctl)
        print("[Step 2/3] Checking UEFI Secure Boot (lanzaboote)...")
        if state["secureBootEnforced"]:
            print("[OK] Secure Boot is enforced.")
        else:
            if not state["setupMode"]:
                raise SystemExit(
                    "[ERROR] Secure Boot is not enforced and firmware is NOT in Setup Mode.\n"
                    "Clear Secure Boot keys in UEFI/BIOS settings to enter Setup Mode, reboot, and re-run `sudo keystone-onboard`."
                )
            if not SBCTL_CERT.is_file():
                subprocess.run([CFG["sbctl"], "create-keys"], check=True)

            sb_helper = load_module(CFG["secure_boot_helper"], "keystone_secure_boot")
            if not verify_boot_signed(sb_helper):
                print("Signing Lanzaboote boot artifacts with host Secure Boot keys...")
                stc = Path("/run/current-system/bin/switch-to-configuration")
                if stc.is_file():
                    subprocess.run([str(stc), "boot"], check=True)
            if not verify_boot_signed(sb_helper):
                raise SystemExit(
                    "[ERROR] Boot artifacts under /boot/EFI failed signature/payload verification against /var/lib/sbctl/keys/db/db.pem.\n"
                    "Refusing to enroll firmware keys to avoid an unbootable host."
                )
            print("[OK] Verified Lanzaboote bootloader, stubs, and detached kernel/initrd payloads.")
            subprocess.run([CFG["sbctl"], "enroll-keys", "--microsoft"], check=True)
            refresh_trust_collector()
            print(
                "\n[REBOOT REQUIRED] Secure Boot keys enrolled in firmware.\n"
                "  1. Reboot: sudo systemctl reboot\n"
                "  2. Unlock once with your saved per-host recovery key.\n"
                "  3. Re-run: sudo keystone-onboard"
            )
            return 75

        # Phase 3: TPM 2.0 Auto-Unlock Enrollment
        print(f"[Step 3/3] Checking TPM 2.0 auto-unlock (target PCRs: {pcr_spec}, pin: {args.pin})...")
        if not state["tpm2Present"]:
            raise SystemExit("[ERROR] No TPM 2.0 device detected (/dev/tpmrm0).")

        if state["hasTpm2"] and state["tpm2PolicyMatches"] and not args.re_enroll:
            print(f"[OK] TPM 2.0 auto-unlock already enrolled and matches policy (PCRs: {state['tpm2Pcrs']}, pin: {state['tpm2Pin']}).")
        else:
            if state["hasTpm2"] and not state["tpm2PolicyMatches"] and not args.re_enroll:
                raise SystemExit(
                    f"[ERROR] Existing TPM 2.0 policy (PCRs={state['tpm2Pcrs']}, pin={state['tpm2Pin']}) "
                    f"does not match target (PCRs={target_pcrs}, pin={args.pin}). Re-run with --re-enroll."
                )
            if not args.pin and not args.allow_pin_downgrade and state["tpm2Pin"]:
                raise SystemExit(
                    f"[ERROR] {args.device} has a PIN-protected TPM2 token; re-run with --pin (or --allow-pin-downgrade)."
                )
            if args.non_interactive and not active_key_file:
                raise SystemExit("[ERROR] --non-interactive requires --unlock-key-file to authorize TPM 2.0 enrollment")

            tpm_cmd = [
                CFG["cryptenroll"],
                args.device,
                "--tpm2-device=auto",
                f"--tpm2-pcrs={pcr_spec}",
                "--wipe-slot=tpm2",
                f"--tpm2-with-pin={'yes' if args.pin else 'no'}",
            ]
            if active_key_file:
                tpm_cmd.append(f"--unlock-key-file={active_key_file}")

            subprocess.run(tpm_cmd, check=True)
            mutated = True

            post = inspect_state(collector, args.device, target_pcrs, args.pin)
            if not (post["hasTpm2"] and post["tpm2PolicyMatches"] and post["hasRecoveryKey"]):
                raise SystemExit("[ERROR] Post-enrollment verification failed (TPM2 policy or recovery key missing)")
            print(f"[OK] TPM 2.0 auto-unlock enrolled (PCRs: {post['tpm2Pcrs']}, pin: {post['tpm2Pin']}; recovery key preserved).")

    if mutated:
        refresh_trust_collector()

    print(
        f"\nKEYSTONE ONBOARDING COMPLETE\n"
        f"  * Per-host recovery key: enrolled & verified\n"
        f"  * UEFI Secure Boot:      enforced (lanzaboote)\n"
        f"  * TPM 2.0 auto-unlock:   PCRs {pcr_spec} (pin: {args.pin})\n"
        f"  * Recovery fallback:     unlock with recovery key and run `sudo keystone-onboard --re-enroll`"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
