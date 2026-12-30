"""Read-only hardware status and opt-in guided root enrollment."""

import argparse
import curses
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

from cryptography.hazmat.primitives import hashes
from smartcard.ExclusiveConnectCardConnection import ExclusiveConnectCardConnection
from ykman.pcsc import ScardSmartCardConnection, list_devices
from yubikit.core.smartcard import ApduError, SW
from yubikit.piv import PivSession, SLOT
from yubikit.support import read_info

INVENTORY = Path("/etc/keystone/root-ca-devices.json")


def retries(session, name):
    try:
        data = getattr(session, "get_" + name + "_metadata")()
    except Exception:
        return "unknown"
    left = data.attempts_remaining
    status = {0: "BLOCKED", 1: "LAST ATTEMPT"}.get(left, "")
    if not status and left < data.total_attempts:
        status = "CAUTION"
    return f"{left}/{data.total_attempts} {status}".rstrip()


def describe_slot(session, slot):
    try:
        key = session.get_slot_metadata(slot)
        origin = "generated" if key.generated else "imported"
        state = f"{key.key_type.name} {origin}  PIN {key.pin_policy.name}  touch {key.touch_policy.name}"
    except ApduError as exc:
        state = "empty" if exc.sw == SW.REFERENCE_DATA_NOT_FOUND else "unknown"
    except Exception:
        state = "unknown"
    try:
        cert = session.get_certificate(slot)
    except ApduError as exc:
        cert = None
        if exc.sw != SW.FILE_NOT_FOUND:
            return [state + " / certificate unknown"]
    except Exception:
        return [state + " / certificate unknown"]
    if cert is None:
        return [state if state == "empty" else state + " / no certificate"]
    if state == "empty":
        state = "certificate only"
    return [state, f"Certificate expires {cert.not_valid_after_utc.date()} UTC",
            "SHA256 " + cert.fingerprint(hashes.SHA256()).hex().upper()]


def device_lines(session):
    pin, puk = retries(session, "pin"), retries(session, "puk")
    rows = [f"  PIV PIN   {pin:<21} PUK   {puk}"]
    if pin.startswith(("0/", "1/")) or "CAUTION" in pin:
        rows.append("  Do not guess the PIN or reset PIV.")
    for slot in (SLOT.SIGNATURE, SLOT.RETIRED1):
        summary, *extra = describe_slot(session, slot)
        rows.append(f"  Slot {int(slot):02X}   {summary}")
        rows.extend("    " + line for line in extra)
    return rows


HELP = [
    "Hardware keys",
    "E  Review root enrollment. Each key can sign its own CA certificate.",
    "D  Inspect firmware, slot policies, expiry dates and fingerprints.",
    "F  Compare configured SSH access and disk unlock in the fleet view.",
    "R  Refresh device status.    Q  Quit.    ?  Return to keys.",
    "",
    "Slot 9C holds a signing key. Slot 82 is used for age decryption.",
    "A certificate alone does not prove trust or access to a host.",
    "PIV and FIDO2 use separate PINs. PUK is the PIV recovery code.",
    "If attempts are low, stop and check your records before continuing.",
]


def capability_lines(session, fleet=True):
    rows = []
    for slot, name in ((SLOT.SIGNATURE, "Root CA"), (SLOT.RETIRED1, "Secret decryption")):
        state, *details = describe_slot(session, slot)
        if details:
            value = "Certificate present" if state != "certificate only" else "Certificate only, key missing"
        elif state == "empty":
            value = "Empty"
        elif state.endswith("/ no certificate"):
            value = "Key only"
        else:
            value = "Unknown"
        rows.append(f"  {name:<25} {value}")
    if fleet:
        rows += [f"  {name:<25} F  View fleet" for name in ("SSH authentication", "Disk unlock")]
    rows.append("")
    for field, name in (("pin", "PIV PIN"), ("puk", "Recovery code (PUK)")):
        count, _, warning = retries(session, field).partition(" ")
        value = count.replace("/", " of ") + " attempts remaining" if "/" in count else "Unknown"
        rows.append(f"  {name:<25} {value}  {warning}".rstrip())
        if warning:
            rows.append("  Do not guess. Check your records before continuing.")
    return rows


def display_name(label):
    return label.removeprefix("yubi-").capitalize() if label.startswith("yubi-") else label


def snapshot(*, summary=False, fleet=True):
    lines = []
    try:
        inventory = json.loads(INVENTORY.read_text())
        names = {digest: label for label, digest in inventory.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        names = {}
        lines.append("Device inventory unavailable. Names cannot be matched.")
    try:
        devices = list_devices()
    except Exception:
        return ["Smart-card service unavailable. PIN and PUK counts unknown."]
    seen = set()
    for device in devices:
        try:
            # Avoid ykman's automatic agent termination on contention.
            reader = ExclusiveConnectCardConnection(device.reader.createConnection())
            with ScardSmartCardConnection(reader) as connection:
                info = read_info(connection, device.pid)
                digest = hashlib.sha256(str(info.serial).encode()).hexdigest()
                label = names.get(digest, "Unregistered key")
                session = PivSession(connection)
                rows = capability_lines(session, fleet) if summary else device_lines(session)
                seen.add(digest)
                header = (f"{display_name(label):<27} Connected   •   Firmware {info.version}"
                          if summary else f"{label}   Connected   Firmware {info.version}")
                lines.extend([header, *rows, ""])
        except Exception:
            lines += ["Reader busy or unavailable. Retry counts unknown.", ""]
    if not devices:
        lines.append("No USB YubiKey detected. Insert a key to read its PIV status.")
    for digest, label in sorted(names.items(), key=lambda item: item[1]):
        if digest not in seen:
            if summary:
                lines.extend([f"{display_name(label):<27} Disconnected",
                              "  Connect this key to inspect its credentials.", ""])
            else:
                lines.append(f"{label}   Not detected   PIN / PUK unknown")
    return lines


# Read only the options this view needs. Never evaluate system.build.toplevel,
# SSH to fleet hosts, or return FIDO credentials or SSH private handles.
FLEET_QUERY = """
builtins.mapAttrs (_: host:
  let
    c = host.config;
    p = c.keystone.hardwareKeyProjection or {};
    ssh = c.services.openssh;
  in {
    sshEnabled = ssh.enable;
    rootLogin = ssh.settings.PermitRootLogin or null;
    pubkey = ssh.settings.PubkeyAuthentication or null;
    rootKeys = c.users.users.root.openssh.authorizedKeys.keys;
    registrations = builtins.mapAttrs (_: k: {
      id = builtins.hashString "sha256" k.serial;
      ssh = k.consumers.rootSsh;
    }) (p.keys or {});
    volumes = builtins.mapAttrs (name: v: {
      uuid = v.installed.uuid or null;
      tokens = builtins.mapAttrs (_: e: e.token) (v.installed.enrollments or {});
      options = c.boot.initrd.luks.devices.${name}.crypttabExtraOpts or [];
    }) (p.luks or {});
  })
"""


def identities(keys):
    # Compare the algorithm and blob, excluding optional trailing comments.
    return {tuple(k.split()[:2]) for k in keys if len(k.split()) >= 2 and k.startswith("sk-")}


def key_names(keys, registered):
    present = identities(keys)
    return sorted(label for label, values in registered.items() if present & values)


def local_evidence(host, registered, inspect_luks):
    rows = ["LOCAL EVIDENCE   •   No unlock or SSH login attempted"]
    try:
        keys = Path("/etc/ssh/authorized_keys.d/root").read_text().splitlines()
        rows.append("  Root authorized_keys: " + (", ".join(key_names(keys, registered)) or "no matches"))
    except OSError:
        rows.append("  Root authorized_keys: unknown")
    try:
        config = Path("/etc/ssh/sshd_config").read_text().splitlines()
        for line in config:
            parts = line.split()
            if parts and parts[0].lower() == "match":
                break
            if parts and parts[0].lower() in ("permitrootlogin", "pubkeyauthentication"):
                rows.append("  sshd_config: " + " ".join(parts))
    except OSError:
        rows.append("  sshd_config: unknown")
    try:
        config = Path("/etc/ssh/ssh_config").read_text().splitlines()
        handles = set()
        for line in config:
            parts = line.split()
            if len(parts) != 2 or parts[0].lower() != "identityfile":
                continue
            handle = Path(parts[1])
            if handle.parent != Path.home() / ".ssh" or not handle.is_file():
                continue
            public = Path(str(handle) + ".pub")
            if public.is_file():
                handles.update(key_names(public.read_text().splitlines(), registered))
        rows.append("  SSH client handles + matching .pub: " + (", ".join(sorted(handles)) or "no matches"))
    except OSError:
        rows.append("  SSH client handles: unknown")
    for name, volume in host["volumes"].items():
        uuid = volume["uuid"] or ""
        if not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", uuid):
            rows.append(f"  {name}: no recorded UUID")
            continue
        device = Path("/dev/disk/by-uuid") / uuid
        if not device.is_block_device():
            rows.append(f"  {name}: recorded UUID not visible")
            continue
        if not inspect_luks:
            rows.append(f"  {name}: UUID present • token check requires --check-luks")
            continue
        try:
            result = subprocess.run(
                ["/run/wrappers/bin/sudo", "/run/current-system/sw/bin/cryptsetup",
                 "luksDump", "--dump-json-metadata", str(device)],
                stdout=subprocess.PIPE, text=True, timeout=60, check=True,
            )
            metadata = json.loads(result.stdout)
            tokens = metadata["tokens"]
            for key, number in sorted(volume["tokens"].items()):
                token = tokens.get(str(number), {})
                linked = any(str(n) in metadata["keyslots"] for n in token.get("keyslots", []))
                match = token.get("type") == "systemd-fido2" and linked
                status = "FIDO2 slot present" if match else "missing or mismatched"
                rows.append(f"  {name}: {key} recorded token {number} • {status}")
            extra = [idx for idx, token in tokens.items() if token.get("type") == "systemd-fido2"
                     and idx not in {str(n) for n in volume["tokens"].values()}]
            if extra:
                rows.append(f"  {name}: unrecorded FIDO2 tokens " + ", ".join(extra))
            if not volume["tokens"] and not extra:
                rows.append(f"  {name}: no FIDO2 tokens")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            rows.append(f"  {name}: live header unknown")
    return rows


def fleet_rows(hosts, inventory, local, inspect_luks=False):
    registered = {name: set() for name in inventory}
    for host in hosts.values():
        for label, key in host["registrations"].items():
            if inventory.get(label) == key["id"]:
                registered[label].update(identities(key["ssh"]))
    labels = sorted(registered)
    rows = ["FLEET CONFIG   •   Recorded enrollment, not a live login or unlock",
            "  Key order: " + " / ".join(labels) + "   •   - = no record",
            f"{'Host':<21} {'Root SSH keys':<16} {'LUKS target':<13} {'FIDO2 tokens':<14} Boot"]
    policies = {}
    for name, host in sorted(hosts.items()):
        matched = key_names(host["rootKeys"], registered)
        root = host["rootLogin"]
        policy = f"PermitRootLogin={root} PubkeyAuthentication={host['pubkey']}"
        policies.setdefault(policy, []).append(name)
        if not host["sshEnabled"] or root in ("no", False) or host["pubkey"] in (False, "no"):
            ssh = "disabled"
        elif root not in ("yes", True, "prohibit-password", "without-password") or host["pubkey"] not in (True, "yes"):
            ssh = "restricted / ?"
        else:
            ssh = " / ".join("yes" if k in matched else "-" if registered[k] else "?" for k in labels)
        if not host["volumes"]:
            rows.append(f"{name:<21} {ssh:<16} no managed LUKS target")
        for target, vol in sorted(host["volumes"].items()):
            slots = " / ".join(str(vol["tokens"].get(k, "-")) for k in labels)
            auto = "fido2-device=auto" in vol["options"]
            boot = "auto" if auto else "off"
            if auto != bool(vol["tokens"]):
                boot += " !"
            rows.append(f"{name:<21} {ssh:<16} {target:<13} {slots:<14} {boot}")
    rows += ["  Boot = FIDO2 auto • ! = boot option and recorded tokens differ",
             "  Root SSH = sshd enabled, root public-key policy and matching key",
             "  ? = unknown • Other SSH restrictions may apply.", ""]
    for policy, members in policies.items():
        rows.append(f"  {policy} ({len(members)} hosts)")
    rows.append("")
    if local in hosts:
        rows.extend(local_evidence(hosts[local], registered, inspect_luks))
    return rows


def load_fleet(flake, inspect_luks=False):
    try:
        inventory = json.loads(INVENTORY.read_text())
        result = subprocess.run(
            ["nix", "eval", "--offline", "--no-write-lock-file", "--json",
             str(flake) + "#nixosConfigurations", "--apply", FLEET_QUERY],
            capture_output=True, text=True, timeout=60, check=True,
        )
        return fleet_rows(json.loads(result.stdout), inventory, socket.gethostname(), inspect_luks)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return ["Fleet status unknown. Check the local flake, inventory and cached inputs."]


def dashboard(screen, fleet, defaults):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.timeout(250)
    if curses.has_colors():
        curses.use_default_colors()
        for i, color in enumerate((curses.COLOR_CYAN, curses.COLOR_YELLOW, curses.COLOR_RED), 1):
            curses.init_pair(i, color, -1)
    refresh = 0
    offset = 0
    view = "keys"
    while True:
        if time.monotonic() >= refresh:
            if view == "help":
                rows = HELP
            elif view == "fleet":
                rows = fleet
            else:
                rows = snapshot(summary=view == "keys", fleet=bool(fleet))
            stamp = time.strftime("%H:%M:%S")
            refresh = time.monotonic() + 3
        height, width = screen.getmaxyx()
        room = max(1, height - 5)
        offset = min(max(0, offset), max(0, len(rows) - room))
        screen.erase()

        def draw(y, text, color=0):
            if 0 <= y < height and width > 1:
                attr = curses.A_BOLD if color else 0
                if color and curses.has_colors():
                    attr |= curses.color_pair(color)
                screen.addnstr(y, 0, text, width - 1, attr)

        draw(0, f"KS SECRETS    Hardware {view}    {stamp}", 1)
        draw(1, "Fleet snapshot at startup   •   No remote probes" if view == "fleet" else
             "Read only   •   E opens enrollment")
        for y, row in enumerate(rows[offset:offset + room], 3):
            danger = row.endswith(" !") or any(word in row for word in ("BLOCKED", "LAST ATTEMPT", "Do not guess"))
            caution = any(word in row for word in ("CAUTION", "unknown", "unavailable"))
            draw(y, row, 3 if danger else 2 if caution else 1 if "Connected" in row else 0)
        toggle = "f fleet/keys   " if fleet else ""
        draw(height - 1, f"e enroll roots   {toggle}d details   ? help   r refresh   q quit", 1)
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (ord("e"), ord("E")):
            screen.timeout(-1)
            curses.def_prog_mode()
            curses.endwin()
            try:
                subprocess.run([str(Path(__file__).resolve().with_name("init-root-ca")),
                                "--guided", *defaults])
            except KeyboardInterrupt:
                pass
            finally:
                curses.reset_prog_mode()
                curses.cbreak()
                curses.noecho()
                screen.keypad(True)
                screen.timeout(250)
                screen.clearok(True)
                refresh = 0
        target = {ord("d"): "details", ord("D"): "details", ord("?"): "help"}.get(key)
        if key in (ord("f"), ord("F")) and fleet:
            target = "fleet"
        if target:
            view = "keys" if view == target else target
            offset = 0
            refresh = 0
        if key in (ord("r"), ord("R")):
            refresh = 0
        if key in (curses.KEY_DOWN, curses.KEY_UP):
            offset += 1 if key == curses.KEY_DOWN else -1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="ks secrets tui", description=__doc__)
    parser.add_argument("--once", action="store_true", help="print a single read-only PIV snapshot")
    parser.add_argument("--fleet", action="store_true", help="read fleet root SSH and LUKS configuration once")
    parser.add_argument("--fleet-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--check-luks", action="store_true", help="also read local LUKS headers with sudo")
    for field in ("name", "primary", "recovery"):
        parser.add_argument("--" + field, help="preselect enrollment " + field)
    parser.add_argument("--summary", action="store_true", help="show capabilities")
    parser.add_argument("--key-help", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.key_help:
        print(*HELP, sep="\n")
        sys.exit(0)
    if args.check_luks and not args.fleet:
        parser.error("--check-luks requires --fleet")
    fleet = []
    if args.fleet:
        if not args.fleet_root:
            parser.error("select a fleet with ks --flake PATH secrets tui --fleet")
        print("Reading fleet configuration locally…", file=sys.stderr, flush=True)
        fleet = load_fleet(args.fleet_root, args.check_luks)
    if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        if not args.summary:
            print("KS SECRETS   PIV attempts remaining / total   READ ONLY")
        print(*snapshot(summary=args.summary), "", *fleet, sep="\n")
    else:
        try:
            defaults = [part for field in ("name", "primary", "recovery")
                        if getattr(args, field) for part in ("--" + field, getattr(args, field))]
            curses.wrapper(dashboard, fleet, defaults)
        except KeyboardInterrupt:
            pass
