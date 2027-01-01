"""Sign an OpenBao PKI Intermediate CA CSR with an enrolled YubiKey Root CA (PIV slot 9C)."""

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import warnings

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID
from ykman.device import list_all_devices
from ykman.piv import sign_certificate_builder
from yubikit.core import InvalidPinError
from yubikit.core.smartcard import SmartCardConnection
from yubikit.piv import KEY_TYPE, PIN_POLICY, SLOT, TOUCH_POLICY, PivSession

INVENTORY = Path("/etc/keystone/root-ca-devices.json")
SLOT_ID = SLOT.SIGNATURE
PEM = serialization.Encoding.PEM
MAX_VALIDITY_DAYS = 365 * 5
DEFAULT_MOUNT = "pki_fleet_int"
DEFAULT_CN = "ncrmro Fleet Supply Chain Intermediate CA"
MOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SystemExit(f"OpenBao request redirected (HTTP {code}); refusing to follow redirects with credentials.")


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def validate_openbao_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    require(
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment,
        "OpenBao URL must be a credential-free https:// endpoint without query or fragment.",
    )
    return url.rstrip("/")


def validate_mount(mount: str) -> str:
    require(bool(MOUNT_RE.fullmatch(mount)), f"Invalid OpenBao PKI mount name: {mount!r}")
    return mount


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def build_intermediate_certificate(
    csr: x509.CertificateSigningRequest,
    root_cert: x509.Certificate,
    *,
    now: dt.datetime,
    days: int,
) -> x509.CertificateBuilder:
    """Build a constrained pathlen=0 code-signing Intermediate CA certificate.

    Never copies extensions from the CSR; all CA constraints, key usages,
    and extended key usages are hardcoded here.
    """
    require(csr.is_signature_valid, "CSR signature is invalid.")
    pub = csr.public_key()
    require(
        isinstance(pub, ec.EllipticCurvePublicKey)
        and isinstance(pub.curve, (ec.SECP256R1, ec.SECP384R1)),
        "Intermediate CSR must use ECDSA P-256 or P-384.",
    )
    require(1 <= days <= MAX_VALIDITY_DAYS, f"Validity must be between 1 and {MAX_VALIDITY_DAYS} days.")
    cn_attrs = csr.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    require(len(cn_attrs) == 1 and bool(cn_attrs[0].value.strip()), "CSR must contain exactly one non-empty Common Name.")

    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, cn_attrs[0].value.strip())])
    expiry = min(now + dt.timedelta(days=days), root_cert.not_valid_after_utc)
    require(expiry > now, "Signing root certificate has already expired.")
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(root_cert.subject)
        .public_key(pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(expiry)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_cert.public_key()),
            critical=False,
        )
    )


def verify_intermediate_chain(root_pem: bytes, intermediate_pem: bytes) -> None:
    """Verify the signed intermediate against the signing root with strict offline OpenSSL."""
    with tempfile.TemporaryDirectory() as tmp:
        root_file = Path(tmp) / "root.pem"
        int_file = Path(tmp) / "intermediate.pem"
        root_file.write_bytes(root_pem)
        int_file.write_bytes(intermediate_pem)
        proc = subprocess.run(
            [
                "openssl",
                "verify",
                "-no-CApath",
                "-no-CAstore",
                "-x509_strict",
                "-CAfile",
                str(root_file),
                str(int_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        require(proc.returncode == 0, f"OpenSSL verification failed: {proc.stderr.strip() or proc.stdout.strip()}")


def openbao_request(base_url: str, token: str, path: str, payload: dict | None = None, *, raw_bytes: bool = False):
    url = f"{base_url.rstrip('/')}/v1/{path.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Vault-Token"] = token
    req = urllib.request.Request(
        url,
        data=data,
        method="POST" if payload is not None else "GET",
        headers=headers,
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=20) as resp:
            raw = resp.read()
            if raw_bytes:
                return raw
            text = raw.decode("utf-8")
            return json.loads(text) if text.strip() else {}
    except urllib.error.HTTPError as exc:
        if exc.code == 403 and "intermediate/generate" in path:
            raise SystemExit(
                f"OpenBao denied {path} (HTTP 403). Ensure pki_fleet_int is mounted by running "
                "./k8s-cluster/apps/openbao/reconfigure-ocean.py from ~/repos/ncrmro/ks-config on main."
            ) from None
        raise SystemExit(f"OpenBao API {path} failed (HTTP {exc.code}).") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"Cannot reach OpenBao at {base_url}: {exc.reason}") from None


def _load_remote_terminal():
    ks_dir = str(Path(__file__).resolve().parent)
    if ks_dir not in sys.path:
        sys.path.insert(0, ks_dir)
    from ks_cli import remote_terminal

    return remote_terminal


def acquire_openbao_token(
    base_url: str,
    oidc_role: str,
    *,
    env: dict[str, str] | None = None,
    stdin_isatty: bool | None = None,
    system_name: str | None = None,
    prompt_fn=None,
) -> tuple[str, bool]:
    e = os.environ if env is None else env
    rt = _load_remote_terminal()
    for var in ("BAO_TOKEN", "OPENBAO_TOKEN", "VAULT_TOKEN"):
        val = (e.get(var) or "").strip()
        if val:
            try:
                return rt.checked_openbao_token(val, var), False
            except ValueError as exc:
                raise SystemExit(f"ks: {exc}") from None
    if rt.is_remote_or_headless_tty(env=e, stdin_isatty=stdin_isatty, system_name=system_name):
        return rt.prompt_openbao_token(base_url, role=oidc_role, prompt_fn=prompt_fn), True
    bao = shutil.which("bao") or "/run/current-system/sw/bin/bao"
    require(Path(bao).is_file(), "bao CLI not found; install openbao or set BAO_TOKEN.")
    print(f"Signing in to OpenBao ({base_url}) via OIDC role={oidc_role} (check your browser)...", flush=True)
    proc = subprocess.run(
        [bao, "login", "-no-store", "-field=token", "-method=oidc", f"role={oidc_role}"],
        env={**e, "BAO_ADDR": base_url, "VAULT_ADDR": base_url},
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    require(proc.returncode == 0 and bool(proc.stdout.strip()), "OpenBao OIDC login failed or was cancelled.")
    return proc.stdout.strip(), True


def revoke_openbao_token(base_url: str, token: str) -> None:
    try:
        openbao_request(base_url, token, "auth/token/revoke-self", {})
    except SystemExit:
        pass


def read_pin(session: PivSession, label: str) -> str:
    pin_info = session.get_pin_metadata()
    attempts = pin_info.attempts_remaining
    try:
        puk_info = session.get_puk_metadata()
        puk_text = f"PUK {puk_info.attempts_remaining}/{puk_info.total_attempts}"
    except Exception:
        puk_text = "PUK unknown"
    print(f"{label} • Attempts remaining • PIV PIN {attempts}/{pin_info.total_attempts} • {puk_text}")
    require(attempts > 0, "PIV PIN blocked. Use PUK recovery. Never reset PIV.")
    if attempts == 1:
        print("Last attempt. A wrong PIN will block PIV. Cancel if unsure.")
    while True:
        pin = getpass.getpass(f"{label} PIV PIN (Enter to cancel): ")
        require(pin, "Cancelled before PIN verification.")
        if not 6 <= len(pin.encode()) <= 8:
            print("Expected 6–8 bytes. Nothing sent to the device.")
            continue
        repeat = getpass.getpass("Repeat PIV PIN locally (Enter to cancel): ")
        require(repeat, "Cancelled before PIN verification.")
        if pin == repeat:
            return pin
        print("Entries differ. Nothing sent to the device.")


def select_device(label: str | None, inventory_path: Path):
    require(inventory_path.is_file(), f"Hardware key inventory missing: {inventory_path}")
    inventory = json.loads(inventory_path.read_text())
    by_digest = {digest: name for name, digest in inventory.items()}
    devices = list_all_devices([SmartCardConnection])
    if label:
        require(label in inventory, f"Unknown hardware key {label!r}. Registered: {', '.join(sorted(inventory))}")
        expected = inventory[label]
        matches = [
            (dev, label)
            for dev, info in devices
            if hashlib.sha256(str(info.serial).encode()).hexdigest() == expected
        ]
        require(len(matches) == 1, f"Connect {label} (found {len(matches)} matching devices out of {len(devices)}).")
        return matches[0]
    matches = []
    for dev, info in devices:
        digest = hashlib.sha256(str(info.serial).encode()).hexdigest()
        if digest in by_digest:
            matches.append((dev, by_digest[digest]))
    require(
        len(matches) == 1,
        f"Connect exactly one registered Root CA YubiKey (found {len(matches)} of {len(devices)} connected).",
    )
    return matches[0]


def run_sign(args) -> int:
    require(
        os.geteuid() != 0 and sys.stdin.isatty() and sys.stdout.isatty(),
        "Run as your normal user in an interactive terminal.",
    )
    openbao_url = validate_openbao_url(args.openbao) if args.openbao else None
    mount = validate_mount(args.mount)
    token = ""
    temporary_token = False

    try:
        if openbao_url:
            token, temporary_token = acquire_openbao_token(openbao_url, args.oidc_role)
            print(f"Generating ECDSA P-384 intermediate CSR in OpenBao ({mount})...", flush=True)
            resp = openbao_request(
                openbao_url,
                token,
                f"{mount}/intermediate/generate/internal",
                {"common_name": args.cn, "key_type": "ec", "key_bits": 384},
            )
            csr_pem = ((resp.get("data") or {}).get("csr") or "").encode("utf-8")
            require(bool(csr_pem), "OpenBao did not return a CSR.")
            csr = x509.load_pem_x509_csr(csr_pem)
        else:
            require(args.csr and args.out, "Provide --openbao URL or both --csr and --out.")
            require(args.csr.is_file(), f"CSR file not found: {args.csr}")
            csr = x509.load_pem_x509_csr(args.csr.read_bytes())

        device, label = select_device(args.device, args.inventory)
        with device.open_connection(SmartCardConnection) as conn:
            session = PivSession(conn)
            meta = session.get_slot_metadata(SLOT_ID)
            require(
                meta.generated
                and meta.key_type == KEY_TYPE.ECCP384
                and meta.pin_policy == PIN_POLICY.ALWAYS
                and meta.touch_policy == TOUCH_POLICY.ALWAYS,
                f"Slot 9C on {label} does not hold a valid generated P-384 PIN+touch root key.",
            )
            root_cert = session.get_certificate(SLOT_ID)
            require(
                root_cert.public_key() == meta.public_key
                and root_cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca,
                f"Slot 9C certificate on {label} is not a matching Root CA certificate.",
            )
            now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
            builder = build_intermediate_certificate(csr, root_cert, now=now, days=args.days)

            root_fp = root_cert.fingerprint(hashes.SHA256()).hex().upper()
            csr_cn = csr.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
            print("")
            print(f"Signing Root:  {label} ({root_cert.subject.rfc4514_string()})")
            print(f"Root SHA-256:  {root_fp}")
            print(f"Intermediate:  CN={csr_cn}")
            print(f"Constraints:   CA:TRUE, pathlen:0 • keyCertSign, cRLSign • EKU: codeSigning • {args.days} days")
            if openbao_url:
                print(f"Target:        {openbao_url}/v1/{args.mount}/intermediate/set-signed")
            answer = input('Type "SIGN" to proceed or Enter to cancel: ').strip()
            require(answer == "SIGN", "Cancelled.")

            pin = read_pin(session, label)
            try:
                session.verify_pin(pin)
            except InvalidPinError as exc:
                raise SystemExit(
                    f"{label}: PIV PIN rejected. {exc.attempts_remaining} attempts remaining. Do not guess or reset PIV."
                ) from None
            del pin

            print("Touch the YubiKey when it flashes to sign the Intermediate CA certificate.", flush=True)
            signed_cert = sign_certificate_builder(session, SLOT_ID, KEY_TYPE.ECCP384, builder, hashes.SHA384)

        root_cert.public_key().verify(
            signed_cert.signature,
            signed_cert.tbs_certificate_bytes,
            ec.ECDSA(hashes.SHA384()),
        )
        root_pem = root_cert.public_bytes(PEM)
        int_pem = signed_cert.public_bytes(PEM)
        verify_intermediate_chain(root_pem, int_pem)

        chain_pem = int_pem + root_pem
        out_path = args.out
        chain_path = args.chain_out
        if openbao_url and out_path is None:
            state_dir = Path.home() / ".local/state/keystone/root-ca/intermediates"
            state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            out_path = state_dir / f"{mount}.pem"
            chain_path = chain_path or (state_dir / f"{mount}.chain.pem")

        if out_path:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(int_pem)
        if chain_path:
            chain_path.parent.mkdir(parents=True, exist_ok=True)
            chain_path.write_bytes(chain_pem)

        if openbao_url:
            print(f"Importing signed intermediate chain into OpenBao ({mount})...", flush=True)
            openbao_request(
                openbao_url,
                token,
                f"{mount}/intermediate/set-signed",
                {"certificate": chain_pem.decode("utf-8")},
            )
            live_pem = openbao_request(openbao_url, "", f"{mount}/ca/pem", raw_bytes=True)
            live_cert = x509.load_pem_x509_certificate(live_pem)
            require(
                live_cert.fingerprint(hashes.SHA256()) == signed_cert.fingerprint(hashes.SHA256()),
                "OpenBao live intermediate CA readback fingerprint mismatch.",
            )

        int_fp = signed_cert.fingerprint(hashes.SHA256()).hex().upper()
        print("")
        print(f"Intermediate SHA-256:  {int_fp}")
        if out_path:
            print(f"Certificate saved:     {out_path}")
        if chain_path:
            print(f"Full chain saved:      {chain_path}")
        if openbao_url:
            print(f"OpenBao mount active:  {openbao_url}/v1/{mount}")
        return 0
    finally:
        if temporary_token and token and openbao_url:
            revoke_openbao_token(openbao_url, token)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="ks secrets sign-intermediate",
        description="Sign an OpenBao PKI Intermediate CA CSR with an enrolled YubiKey Root CA (PIV slot 9C).",
    )
    parser.add_argument("--device", help="registered hardware key name (auto-detects single connected root if omitted)")
    parser.add_argument("--openbao", help="live OpenBao URL (generates CSR, signs with YubiKey, and imports chain)")
    parser.add_argument("--mount", default=DEFAULT_MOUNT, help=f"OpenBao PKI mount (default: {DEFAULT_MOUNT})")
    parser.add_argument("--cn", default=DEFAULT_CN, help=f"Intermediate Common Name (default: {DEFAULT_CN!r})")
    parser.add_argument("--oidc-role", default="admin", help="OpenBao OIDC role (default: admin)")
    parser.add_argument("--csr", type=Path, help="path to PEM-encoded PKCS#10 intermediate CSR (offline mode)")
    parser.add_argument("--out", type=Path, help="output path for signed intermediate certificate PEM")
    parser.add_argument("--chain-out", type=Path, help="optional output path for intermediate + root PEM chain")
    parser.add_argument("--days", type=int, default=730, help="validity in days (default: 730, max: 1825)")
    parser.add_argument("--pause", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inventory", type=Path, default=INVENTORY, help=argparse.SUPPRESS)
    args = parser.parse_args()

    rc = 0
    try:
        rc = run_sign(args)
    except SystemExit as exc:
        if isinstance(exc.code, str) and exc.code:
            print(exc.code, file=sys.stderr)
            rc = 1
        elif isinstance(exc.code, int):
            rc = exc.code
        else:
            rc = 1
    if args.pause and sys.stdin.isatty():
        try:
            input("\nPress Enter to return to KS Secrets...")
        except (EOFError, KeyboardInterrupt):
            pass
    return rc


if __name__ == "__main__":
    os.umask(0o077)
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        raise SystemExit(main())
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("Cancelled.") from None
