#!/usr/bin/env python3
"""Break-glass YubiKey PIV slot 9C leaf cert signer for `ks publish --signer yubikey`.

Auto-detects any connected YubiKey whose slot 9C Root CA cert is enrolled in
the fleet's `fleet-root-ca.pem` bundle, generates an ephemeral ECDSA P-256 key,
signs 30-day code-signing leaf cert(s), and verifies them offline with OpenSSL.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PEM = serialization.Encoding.PEM
DNS_CN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def require(cond: bool, msg: str) -> None:
    if not cond:
        print(f"sign-channel-leaf: {msg}", file=sys.stderr)
        raise SystemExit(1)


def load_root_bundle(path: Path) -> list[x509.Certificate]:
    raw = path.read_bytes()
    certs = x509.load_pem_x509_certificates(raw)
    require(bool(certs), f"no certificates found in {path}")
    return certs


def build_leaf_tbs(
    *,
    cn: str,
    leaf_pub: ec.EllipticCurvePublicKey,
    root_cert: x509.Certificate,
    days: int,
    now: dt.datetime | None = None,
) -> x509.CertificateBuilder:
    require(bool(DNS_CN_RE.match(cn)), f"invalid DNS common name: {cn!r}")
    require(1 <= days <= 90, f"--days must be between 1 and 90 (got {days})")
    ts = now or dt.datetime.now(dt.timezone.utc)
    not_before = ts - dt.timedelta(minutes=5)
    not_after = min(ts + dt.timedelta(days=days), root_cert.not_valid_after_utc)
    require(not_after > ts, "root CA certificate is expired")
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(root_cert.subject)
        .public_key(leaf_pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(cn)]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_pub), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                root_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
            ),
            critical=False,
        )
    )


def verify_leaf_offline(leaf_pem: bytes, chain_pem: bytes, root_bundle_path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        chain_file = Path(tmp) / "chain.pem"
        leaf_file = Path(tmp) / "leaf.crt"
        chain_file.write_bytes(chain_pem)
        leaf_file.write_bytes(leaf_pem)
        proc = subprocess.run(
            [
                "openssl",
                "verify",
                "-no-CApath",
                "-no-CAstore",
                "-purpose",
                "codesign",
                "-x509_strict",
                "-check_ss_sig",
                "-CAfile",
                str(root_bundle_path),
                "-untrusted",
                str(chain_file),
                str(leaf_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        require(proc.returncode == 0, f"offline leaf verification failed: {proc.stderr.strip() or proc.stdout.strip()}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="sign-channel-leaf")
    parser.add_argument("--root-bundle", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--spec", action="append", required=True, metavar="PREFIX=CN")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args()

    specs: list[tuple[str, str]] = []
    for raw in args.spec:
        prefix, sep, cn = raw.partition("=")
        require(sep == "=" and bool(prefix) and bool(DNS_CN_RE.match(cn)), f"invalid --spec {raw!r}")
        specs.append((prefix, cn))

    roots = load_root_bundle(args.root_bundle)
    enrolled_fps = {c.fingerprint(hashes.SHA256()): c for c in roots}

    from ykman.device import list_all_devices
    from yubikit.core.smartcard import SmartCardConnection
    from yubikit.piv import KEY_TYPE, PivSession, SLOT

    devices = list_all_devices()
    require(bool(devices), "no YubiKey detected; plug in an enrolled Root CA YubiKey")

    matched = None
    for dev, info in devices:
        with dev.open_connection(SmartCardConnection) as conn:
            piv = PivSession(conn)
            try:
                slot_cert = piv.get_certificate(SLOT.SIGNATURE)
            except Exception:
                continue
            fp = slot_cert.fingerprint(hashes.SHA256())
            if fp in enrolled_fps:
                matched = (dev, info.serial, slot_cert)
                break

    require(matched is not None, "no connected YubiKey has an enrolled slot 9C Root CA matching --root-bundle")
    dev, serial, root_cert = matched
    label = f"YubiKey #{serial}"
    print(f"sign-channel-leaf: auto-selected {label} ({root_cert.subject.rfc4514_string()})", file=sys.stderr)

    os.umask(0o077)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(args.out_dir, 0o700)

    with dev.open_connection(SmartCardConnection) as conn:
        piv = PivSession(conn)
        pin_meta = piv.get_pin_metadata()
        require(pin_meta.attempts_remaining > 0, "PIV PIN blocked")
        pin = getpass.getpass(f"{label} PIV PIN ({pin_meta.attempts_remaining} attempts left): ")
        require(6 <= len(pin.encode()) <= 8, "expected 6-8 byte PIV PIN")
        piv.verify_pin(pin)

        class _YubiKeySigner:
            def sign(self, data: bytes, algorithm: hashes.HashAlgorithm) -> bytes:
                return piv.sign(SLOT.SIGNATURE, KEY_TYPE.ECCP384, data, algorithm)

        root_pem = root_cert.public_bytes(PEM)
        for prefix, cn in specs:
            leaf_key = ec.generate_private_key(ec.SECP256R1())
            builder = build_leaf_tbs(cn=cn, leaf_pub=leaf_key.public_key(), root_cert=root_cert, days=args.days)
            print(f"Touch {label} to sign {cn} ({args.days}d leaf cert)...", file=sys.stderr, flush=True)
            # Sign using cryptography's CertificateBuilder with YubiKey PIV ECDSA P-384
            leaf_cert = builder.sign(private_key=_YubiKeySigner(), algorithm=hashes.SHA384())  # type: ignore[arg-type]
            leaf_pem = leaf_cert.public_bytes(PEM)
            verify_leaf_offline(leaf_pem, root_pem, args.root_bundle)

            key_path = args.out_dir / f"{prefix}.key"
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(
                    fd,
                    leaf_key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
                )
            finally:
                os.close(fd)
            (args.out_dir / f"{prefix}.crt").write_bytes(leaf_pem)
            (args.out_dir / f"{prefix}.chain").write_bytes(root_pem)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
