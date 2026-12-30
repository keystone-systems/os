"""Interactive PIV enrollment. Only the temporary firewall service runs as root."""

import argparse
import datetime as dt
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import warnings
from contextlib import contextmanager

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from ykman.device import list_all_devices
from ykman.piv import get_pivman_data, get_pivman_protected_data, sign_certificate_builder
from yubikit.core import InvalidPinError
from yubikit.core.smartcard import ApduError, SmartCardConnection, SW
from yubikit.piv import KEY_TYPE, PIN_POLICY, SLOT, TOUCH_POLICY, PivSession

HERE = Path(__file__).resolve().parent
GUIDE = "https://git.ncrmro.com/ks/os/src/branch/main/docs/os/root-ca.md#fully-offline-ceremony"
INVENTORY = Path("/etc/keystone/root-ca-devices.json")
SLOT_ID = SLOT.SIGNATURE
PEM = serialization.Encoding.PEM


def require(condition, message):
    if not condition:
        raise SystemExit(message)


class Console:
    def note(self, text, **kwargs):
        print(text, **kwargs)

    def ask(self, prompt, *, secret=False):
        return getpass.getpass(prompt) if secret else input(prompt)

    def step(self, title):
        pass

    def before_guard(self):
        pass

    def after_guard(self):
        pass


CONSOLE = Console()


def confirm(action, label=None, ui=CONSOLE):
    if ui is not CONSOLE:
        prompts = {
            "ISOLATE": "Temporarily disconnect LAN, internet, SSH and forwarded traffic?",
            "GENERATE": f"Generate a permanent root key on {label} in slot 9C?",
            "KEEP": f"Continue using the verified existing root on {label}?",
        }
        if ui.ask(prompts[action] + "  Y then Enter to proceed. Enter alone cancels. ").strip().lower() in {"y", "yes"}:
            return
        raise SystemExit("Cancelled.")
    # The connected device has already been matched to the declared serial.
    # Keep accepting the old full phrase, but never accept another device name.
    accepted = {action}
    if label:
        accepted.add(f"{action} {label}")
    while True:
        answer = ui.ask(f'Type "{action}" to proceed or "CANCEL" to stop: ').strip()
        if answer in accepted:
            return
        if answer.upper() in {"CANCEL", "QUIT", "EXIT", "NO", "N"}:
            raise SystemExit("Cancelled.")
        ui.note("No action taken. Try again.")


@contextmanager
def isolated(ui=CONSOLE):
    table = "ks_root_" + os.urandom(12).hex()
    ui.before_guard()
    print(f"Emergency cleanup from another local console: sudo @nft@ delete table inet {table}",
          flush=True)
    # The service owns cleanup even if this process is killed. Use an independent
    # deadline in case a stalled terminal keeps the pipe open.
    with subprocess.Popen([
        "/run/wrappers/bin/sudo", "@systemdRun@", "--quiet", "--wait", "--pipe",
        "--collect", f"--unit={table}", "--property=RuntimeMaxSec=15min",
        "--property=TimeoutStopSec=10s",
        f"--property=ExecStopPost=@nft@ delete table inet {table}",
        str(HERE / "root-ca-guard"), table,
    ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as guard:
        def check():
            require(guard.poll() is None, "Network guard exited. Stop.")
            guard.stdin.write("check\n")
            guard.stdin.flush()
            require(guard.stdout.readline() == "isolated\n", "Network guard lost. Stop.")

        try:
            require(guard.stdout.readline() == "isolated\n", "Network guard failed.")
            signal.alarm(12 * 60)
            ui.after_guard()
            ui.note("Temporary network block active. Enrollment will stop after 12 minutes.")
            yield check
        finally:
            signal.alarm(0)
            guard.stdin.close()
            if guard.wait() != 0:
                raise SystemExit("Guard exited abnormally. Check the named table locally.")
            ui.note("Temporary firewall table removed.")


def empty(session):
    for read, missing in [(session.get_slot_metadata, SW.REFERENCE_DATA_NOT_FOUND),
                          (session.get_certificate, SW.FILE_NOT_FOUND)]:
        try:
            read(SLOT_ID)
        except ApduError as error:
            if error.sw != missing:
                raise
        else:
            raise SystemExit("9C already contains a key or certificate. Never reset it.")


def save(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def root_template(subject, public, now):
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, subject)])
    expiry = now.replace(year=now.year + 20, day=28 if (now.month, now.day) == (2, 29) else now.day)
    return (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(public).serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(expiry)
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True,
            crl_sign=True, encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public), critical=False)
    )


def read_pin(session, label, check, ui, *, replacing=False):
    pin_info = session.get_pin_metadata()
    attempts = pin_info.attempts_remaining
    try:
        puk = session.get_puk_metadata()
        puk_count = f"{puk.attempts_remaining}/{puk.total_attempts}"
    except Exception:
        puk_count = "unknown"
    ui.note(f"{label}  •  Attempts remaining  •  PIV PIN {attempts}/{pin_info.total_attempts}"
          f"  •  PUK {puk_count}")
    ui.note("Use the PIV PIN for age/SOPS, separate from FIDO2 and sudo.")
    if attempts < pin_info.total_attempts:
        ui.note("Do not guess. Cancel if you are unsure.")
    require(attempts > 0, "PIV PIN blocked. Use the recorded PUK recovery procedure. Do not reset PIV.")
    if attempts == 1:
        ui.note("Last attempt. A wrong PIN will block PIV. Cancel if unsure.")
    if not replacing:
        confirm("GENERATE", label, ui)
    while True:
        check()
        pin = ui.ask(f"{label} PIV PIN (Enter to cancel): ", secret=True)
        require(pin, "Cancelled before PIN verification.")
        if not 6 <= len(pin.encode()) <= 8:
            ui.note("Expected 6–8 bytes. Nothing sent to the device.")
            continue
        check()
        repeat = ui.ask("Repeat PIV PIN locally (Enter to cancel): ", secret=True)
        require(repeat, "Cancelled before PIN verification.")
        if pin == repeat:
            return pin
        ui.note("Entries differ. Nothing sent to the device.")


def verify_pin(session, pin, label, check, *, generated=False):
    check()
    try:
        session.verify_pin(pin)
    except InvalidPinError as exc:
        state = ("A key was already generated. Preserve the files and inspect 9C."
                 if generated else "No key generated on this device.")
        raise SystemExit(
            f"{label}: PIV PIN rejected. {exc.attempts_remaining} attempts remaining. "
            f"{state} Do not guess or reset PIV."
        ) from None


def verified_root(session, directory, subjects):
    paths = [directory / name for name in ("root-ca.pem", "recovery-root-ca.pem")
             if (directory / name).is_file()]
    require(len(paths) == 1, "Partial or ambiguous enrollment. Inspect 9C. Do not reset.")
    cert = x509.load_pem_x509_certificate(paths[0].read_bytes())
    meta = session.get_slot_metadata(SLOT_ID)
    public = meta.public_key
    names = [x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)]) for name in subjects]
    require(meta.generated and meta.pin_policy == PIN_POLICY.ALWAYS
            and meta.touch_policy == TOUCH_POLICY.ALWAYS and meta.key_type == KEY_TYPE.ECCP384
            and session.get_certificate(SLOT_ID) == cert and cert.public_key() == public
            and cert.subject == cert.issuer and cert.subject in names
            and cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca,
            "Saved root does not match the expected device. Stop.")
    public.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA384()))
    return cert


def enroll(session, label, publisher, directory, check, ui=CONSOLE, *, replace=None):
    subject = f"{publisher} {label} Root CA"
    subjects = (subject, f"{publisher} Root CA", f"{publisher} Recovery Root CA")
    old = None
    if directory.exists():
        old = verified_root(session, directory, subjects)
        fingerprint = old.fingerprint(hashes.SHA256()).hex().upper()
        ui.note(f"Existing {label} root, SHA-256 {fingerprint}")
        if replace is None:
            confirm("KEEP", label, ui)
            return old
        require(fingerprint == replace, "Replacement fingerprint does not match slot 9C. Stop.")
        archive = directory.with_name(f"{label}.previous-{fingerprint.lower()}")
        require(not archive.exists(), "Replacement archive already exists. Inspect the saved files.")
        ui.note(f"WARNING: The current {label} private key in slot 9C will be destroyed.")
        require(ui.ask(f'Type "REPLACE {label}" to overwrite slot 9C, or Enter to stop. ').strip()
                == f"REPLACE {label}", "Cancelled.")
    else:
        require(replace is None, "Replacement needs the saved root and matching slot 9C certificate.")
        empty(session)
    require(get_pivman_data(session).has_stored_key, "A PIN-protected management key is required.")
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ui.note(f"{now.isoformat()} • {label} • CN={subject} • 9C • P-384 • 20 years")
    ui.note("Permanent key generation. PIN and touch Always. Verify the clock and device.")
    pin = read_pin(session, label, check, ui, replacing=old is not None)
    verify_pin(session, pin, label, check)
    session.authenticate(get_pivman_protected_data(session).key)
    if old is None:
        empty(session)
    else:
        require(verified_root(session, directory, subjects) == old, "Slot 9C changed. Stop.")
        check()
        directory.rename(archive)
    check()
    directory.mkdir(mode=0o700)
    filename = "root-ca.pem"
    public = session.generate_key(SLOT_ID, KEY_TYPE.ECCP384, PIN_POLICY.ALWAYS, TOUCH_POLICY.ALWAYS)
    save(directory / "public.pem", public.public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    meta = session.get_slot_metadata(SLOT_ID)
    require(meta.generated and meta.public_key == public and meta.pin_policy == PIN_POLICY.ALWAYS
            and meta.touch_policy == TOUCH_POLICY.ALWAYS, "Unexpected key origin or policy.")
    attestation = session.attest_key(SLOT_ID)
    require(attestation.public_key() == public, "Attested public key mismatch.")
    save(directory / "attestation.pem", attestation.public_bytes(PEM))
    save(directory / "device.pem", session.get_certificate(SLOT.ATTESTATION).public_bytes(PEM))
    builder = root_template(subject, public, now)
    check()
    ui.note("Touch the YubiKey when it flashes to self-sign this root.", flush=True)
    verify_pin(session, pin, label, check, generated=True)
    del pin
    cert = sign_certificate_builder(session, SLOT_ID, KEY_TYPE.ECCP384, builder, hashes.SHA384)
    public.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA384()))
    require(cert.public_key() == public and cert.subject == cert.issuer, "Root mismatch.")
    save(directory / filename, cert.public_bytes(PEM))
    check()
    session.put_certificate(SLOT_ID, cert)
    require(session.get_certificate(SLOT_ID) == cert, "Certificate readback mismatch.")
    fingerprint = cert.fingerprint(hashes.SHA256()).hex().upper()
    ui.note(f"{directory / filename}\nSHA-256 {fingerprint}", flush=True)
    ui.note("Record this fingerprint independently. Keep device and attestation files private.")
    return cert


def abort(signum, frame):
    raise SystemExit("Enrollment interrupted. Inspect any partial output and slot before retrying.")


def default_publisher(path=Path("/etc/keystone/admin-username")):
    try:
        return path.read_text().strip() or None
    except FileNotFoundError:
        return None


def main():
    parser = argparse.ArgumentParser(prog="ks secrets init-root-ca", epilog=f"Full offline guide: {GUIDE}")
    parser.add_argument("--guided", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--primary", help="registered hardware key name")
    parser.add_argument("--recovery", help="different registered hardware key name")
    parser.add_argument("--name", help="publisher for both roots (default: fleet admin username)")
    parser.add_argument("--replace-root", action="append", default=[], metavar="DEVICE=SHA256",
                        help="explicitly replace only the specified existing slot 9C root")
    args = parser.parse_args()
    replacements = {}
    for item in args.replace_root:
        label, _, fingerprint = item.partition("=")
        fingerprint = fingerprint.replace(":", "").upper()
        if not label or label in replacements or not re.fullmatch(r"[0-9A-F]{64}", fingerprint):
            parser.error("--replace-root requires a unique DEVICE=SHA256")
        replacements[label] = fingerprint
    args.replace_root = replacements
    if args.name is None:
        args.name = default_publisher()
    if args.guided:
        # Load only the packaged sibling module, never the working directory.
        sys.path.insert(0, str(HERE))
        from root_wizard import guide
        return guide(args, ceremony, INVENTORY)
    if not all((args.primary, args.recovery, args.name)):
        parser.error("provide --primary and --recovery, plus --name when no fleet admin is configured")
    ceremony(args, CONSOLE)


def ceremony(args, ui):
    require(os.geteuid() != 0 and sys.stdin.isatty() and sys.stdout.isatty()
            and not any(os.getenv(k) for k in ("SSH_TTY", "SSH_CONNECTION", "SSH_CLIENT")),
            "Run as your normal user at a local console.")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,45}", args.name), "Invalid publisher name.")
    require(INVENTORY.is_file(), "Activate a host with keystone.hardwareKeys configured first.")
    inventory = json.loads(INVENTORY.read_text())
    labels = (args.recovery, args.primary)
    require(set(args.replace_root) <= set(labels), "Replacement devices must be selected for enrollment.")
    for label in labels:
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", label) and label in inventory
                and len(f"{args.name} {label} Root CA") <= 64,
                "Choose two registered hardware key names that fit the certificate subject.")
    require(inventory[args.primary] != inventory[args.recovery], "Choose two distinct devices.")
    out = Path.home() / ".local/state/keystone/root-ca"
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / ".enrollment.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another enrollment is already running.") from None
        run_steps(args, ui, out, inventory, labels)


def run_steps(args, ui, out, inventory, labels):
    ui.step("1 / 4   Review and isolate")
    guide = f"Full offline guide: {GUIDE}\nLocal copy: {HERE / 'root-ca.md'}"
    if args.guided:
        ui.guide = guide
    ui.note(f"""Devices: {args.recovery}, then {args.primary}    Publisher: {args.name}
Slot 9C • Permanent P-384 keys • PIN and touch always • 20 years
No trust is installed and nothing is published.
WARNING: LAN, internet, SSH and forwarded traffic will stop temporarily.
Use a local console. Software isolation cannot protect a compromised host.
{"?  Offline preparation and local guide" if args.guided else guide}
Use the system password for sudo. PIV comes later.""")
    confirm("ISOLATE", ui=ui)
    if args.guided:
        ui.guide = ""
    certs = {}
    with isolated(ui) as check:
        for number, label in enumerate(labels, 2):
            ui.step(f"{number} / 4   Enroll root   •   {label}")
            ui.note("Network block active. Use only the named device. Isolation limit: 12 minutes total.")
            while True:
                response = ui.ask(f"Connect only {label} and press Enter. ")
                require(response.strip().upper() != "CANCEL", "Cancelled.")
                check()
                devices = list_all_devices([SmartCardConnection])
                if len(devices) != 1:
                    ui.note(f"Detected {len(devices)} devices. Leave only {label} connected.")
                    continue
                device, info = devices[0]
                if hashlib.sha256(str(info.serial).encode()).hexdigest() == inventory[label]:
                    break
                ui.note(f"Wrong device. Remove it and insert {label}. No changes made.")
            with device.open_connection(SmartCardConnection) as conn:
                certs[label] = enroll(PivSession(conn), label, args.name, out / label, check, ui,
                                      replace=args.replace_root.get(label))
            check()
            if args.guided:
                response = ui.ask(f"Record the fingerprint. Remove {label} and press Enter. ")
                require(response.strip().upper() != "CANCEL", "Cancelled.")
        if not args.guided:
            ui.ask("Remove the final YubiKey and press Enter to restore network access. ")
        check()
    ui.step("4 / 4   Enrollment complete")
    ui.note(f"Both roots enrolled. Temporary firewall table removed.\nFiles: {out}")
    ui.note("Verify both fingerprints independently before issuing an intermediate.")
    for label, cert in certs.items():
        ui.note(f"{label} SHA-256\n{cert.fingerprint(hashes.SHA256()).hex().upper()}")


if __name__ == "__main__":
    os.umask(0o077)
    warnings.simplefilter("error", getpass.GetPassWarning)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
        signal.signal(sig, abort)
    try:
        raise SystemExit(main())
    except (EOFError, KeyboardInterrupt, BrokenPipeError):
        raise SystemExit("Stopped. Inspect output and 9C before retrying.") from None
