#!/usr/bin/env python3
"""Offline verifier for signed Keystone Home Manager channel manifests.

Supports two sovereign, zero-Rekor offline verification postures:
1. X.509 certificate chain (`root-ca`): verifies a leaf certificate (and
   optional intermediate chain) against a pinned Root CA PEM (e.g. a
   dual-YubiKey OpenBao Root CA) with `-purpose codesign -x509_strict
   -no-CApath -no-CAstore`, enforces optional RFC 2253 subject and ASN.1 DER
   SAN URI allowlists, enforces P-256 / Ed25519 key algorithms, and verifies
   the detached signature over the exact raw manifest bytes.
2. Pinned public key (`cosign-pub`): verifies a base64-encoded ECDSA P-256
   or Ed25519 signature (compatible with `cosign sign-blob --tlog-upload=false
   --key hashivault://<transit-key>`) against pinned PEM public key(s).

Fails closed on any cryptographic, schema, binding, or staleness violation.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REV_RE = re.compile(r"^[0-9a-f]{40}\Z")
ATTR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*\Z")
SYSTEM_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+\Z")
# Nix store hashes use the 32-char Nix base32 alphabet (0-9, a-d, f-n, p-s, v-z).
STORE_PATH_RE = re.compile(r"^/nix/store/[0-9a-df-np-sv-z]{32}-[A-Za-z0-9._+-]+\Z")
OUTPUT_KEY_RE = re.compile(r"^[A-Za-z0-9._+-]+\Z")
PEM_CERT_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\s+.*?\s+-----END CERTIFICATE-----",
    re.DOTALL,
)
RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z"
)

MAX_FILE_BYTES = 1024 * 1024  # 1 MiB
MAX_CERT_CHAIN_LEN = 8
MAX_FUTURE_SKEW_SECONDS = 300

# DER encoding of OID 2.5.29.17 (id-ce-subjectAltName): 06 03 55 1d 11
SAN_OID_DER = b"\x06\x03\x55\x1d\x11"


class VerificationError(Exception):
    """Raised when manifest verification fails (always fail closed)."""


def _read_bounded_bytes(path: Path, label: str) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise VerificationError(f"cannot stat {label} ({path}): {exc}") from exc
    if size > MAX_FILE_BYTES:
        raise VerificationError(
            f"{label} exceeds maximum allowed size ({size} > {MAX_FILE_BYTES} bytes)"
        )
    try:
        return path.read_bytes()
    except OSError as exc:
        raise VerificationError(f"cannot read {label} ({path}): {exc}") from exc


def _run_openssl(args: list[str], *, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["openssl", *args],
            capture_output=True,
            text=not binary,
            check=False,
        )
    except OSError as exc:
        raise VerificationError(f"failed to invoke openssl: {exc}") from exc


def _decode_signature(sig_path: Path) -> bytes:
    raw_bytes = _read_bounded_bytes(sig_path, "signature")
    try:
        raw_text = raw_bytes.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise VerificationError(f"signature file is not valid ASCII: {exc}") from exc
    if not raw_text:
        raise VerificationError("signature file is empty")
    compact = "".join(raw_text.split())
    try:
        sig_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VerificationError(f"signature is not valid base64: {exc}") from exc
    if not sig_bytes:
        raise VerificationError("decoded signature is empty")
    return sig_bytes


def _classify_pubkey(pubkey_path: Path) -> str:
    """Validate public key is an allowed algorithm: 'ecdsa-p256' or 'ed25519'."""
    res = _run_openssl(["pkey", "-pubin", "-in", str(pubkey_path), "-text", "-noout"])
    if res.returncode != 0:
        raise VerificationError(
            f"invalid public key {pubkey_path.name}: {res.stderr.strip()}"
        )
    text = res.stdout
    if "ED25519 Public-Key:" in text:
        return "ed25519"
    if "Public-Key: (256 bit)" in text and "ASN1 OID: prime256v1" in text:
        return "ecdsa-p256"
    raise VerificationError(
        f"unsupported public key algorithm in {pubkey_path.name} (only ECDSA P-256 and Ed25519 are allowed)"
    )


def _verify_signature_with_pubkey(
    manifest_path: Path, sig_bin_path: Path, pubkey_path: Path
) -> bool:
    key_type = _classify_pubkey(pubkey_path)
    if key_type == "ed25519":
        res = _run_openssl(
            [
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(pubkey_path),
                "-rawin",
                "-in",
                str(manifest_path),
                "-sigfile",
                str(sig_bin_path),
            ]
        )
    else:
        res = _run_openssl(
            [
                "dgst",
                "-sha256",
                "-verify",
                str(pubkey_path),
                "-signature",
                str(sig_bin_path),
                str(manifest_path),
            ]
        )
    return res.returncode == 0


def _extract_pem_certs(path: Path) -> list[str]:
    raw_bytes = _read_bounded_bytes(path, "certificate")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"cannot decode certificate file {path}: {exc}") from exc
    certs = PEM_CERT_RE.findall(text)
    if not certs:
        raise VerificationError(f"no PEM certificates found in {path}")
    return certs


def _read_der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Read one ASN.1 DER TLV at offset -> (tag, value_bytes, next_offset)."""
    if offset >= len(data):
        raise VerificationError("truncated ASN.1 DER structure")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise VerificationError("truncated ASN.1 DER length")
    first_len = data[offset]
    offset += 1
    if first_len < 0x80:
        length = first_len
    else:
        num_octets = first_len & 0x7F
        if num_octets == 0 or num_octets > 4 or offset + num_octets > len(data):
            raise VerificationError("invalid ASN.1 DER length encoding")
        length = int.from_bytes(data[offset : offset + num_octets], "big")
        offset += num_octets
    end = offset + length
    if end > len(data):
        raise VerificationError("ASN.1 DER value exceeds buffer")
    return tag, data[offset:end], end


def _extract_san_uris_from_der(cert_der: bytes) -> list[str]:
    """Parse X.509 v3 SubjectAltName URI entries (tag 0x86) directly from DER."""
    # Certificate ::= SEQUENCE { tbsCertificate, signatureAlgorithm, signatureValue }
    tag, cert_seq, _ = _read_der_tlv(cert_der, 0)
    if tag != 0x30:
        raise VerificationError("leaf certificate DER is not a SEQUENCE")
    tag, tbs, _ = _read_der_tlv(cert_seq, 0)
    if tag != 0x30:
        raise VerificationError("tbsCertificate DER is not a SEQUENCE")

    # Walk tbsCertificate children to find context-specific [3] extensions (tag 0xA3)
    pos = 0
    extensions_seq: bytes | None = None
    while pos < len(tbs):
        child_tag, child_val, pos = _read_der_tlv(tbs, pos)
        if child_tag == 0xA3:
            ext_tag, extensions_seq, _ = _read_der_tlv(child_val, 0)
            if ext_tag != 0x30:
                raise VerificationError("X.509 extensions field is not a SEQUENCE")
            break
    if extensions_seq is None:
        return []

    uris: list[str] = []
    pos = 0
    while pos < len(extensions_seq):
        ext_tag, ext_val, pos = _read_der_tlv(extensions_seq, pos)
        if ext_tag != 0x30:
            continue
        oid_tag, oid_val, inner_pos = _read_der_tlv(ext_val, 0)
        if oid_tag != 0x06 or (bytes([oid_tag, len(oid_val)]) + oid_val) != SAN_OID_DER:
            continue
        # Extension ::= SEQUENCE { extnID, critical BOOLEAN OPTIONAL, extnValue OCTET STRING }
        next_tag, next_val, inner_pos = _read_der_tlv(ext_val, inner_pos)
        if next_tag == 0x01:  # BOOLEAN critical
            next_tag, next_val, _ = _read_der_tlv(ext_val, inner_pos)
        if next_tag != 0x04:
            raise VerificationError("subjectAltName extnValue is not an OCTET STRING")
        gn_tag, gn_seq, _ = _read_der_tlv(next_val, 0)
        if gn_tag != 0x30:
            raise VerificationError("GeneralNames is not a SEQUENCE")
        gn_pos = 0
        while gn_pos < len(gn_seq):
            item_tag, item_val, gn_pos = _read_der_tlv(gn_seq, gn_pos)
            # uniformResourceIdentifier [6] IMPLICIT IA5String -> tag 0x86
            if item_tag == 0x86:
                try:
                    uris.append(item_val.decode("ascii"))
                except UnicodeDecodeError as exc:
                    raise VerificationError(
                        f"non-ASCII URI in SAN extension: {exc}"
                    ) from exc
    return uris


def _split_rfc2253_unescaped(text: str, delimiter: str) -> list[str]:
    """Split an RFC 2253 string on unescaped delimiter characters."""
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append("\\" + ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == delimiter:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    parts.append("".join(buf))
    return parts


def _unescape_rfc2253_value(val: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(val):
        if val[i] == "\\" and i + 1 < len(val):
            nxt = val[i + 1]
            # RFC 2253 hex pair escape \XX
            if i + 2 < len(val) and all(c in "0123456789abcdefABCDEF" for c in val[i + 1 : i + 3]):
                out.append(bytes.fromhex(val[i + 1 : i + 3]).decode("utf-8", errors="replace"))
                i += 3
                continue
            out.append(nxt)
            i += 2
        else:
            out.append(val[i])
            i += 1
    return "".join(out)


def _parse_subject_and_cns(leaf_path: Path) -> tuple[str, list[str]]:
    res = _run_openssl(
        ["x509", "-in", str(leaf_path), "-noout", "-subject", "-nameopt", "RFC2253"]
    )
    if res.returncode != 0:
        raise VerificationError(
            f"failed to parse leaf certificate subject: {res.stderr.strip()}"
        )
    subject_line = res.stdout.strip()
    if subject_line.startswith("subject="):
        subject_rfc2253 = subject_line[len("subject=") :].strip()
    else:
        subject_rfc2253 = subject_line

    cns: list[str] = []
    for rdn in _split_rfc2253_unescaped(subject_rfc2253, ","):
        for ava in _split_rfc2253_unescaped(rdn.strip(), "+"):
            item = ava.strip()
            if "=" in item:
                attr_type, attr_val = item.split("=", 1)
                if attr_type.strip() == "CN":
                    cns.append(_unescape_rfc2253_value(attr_val))
    return subject_rfc2253, cns


def _verify_x509_chain(
    manifest_path: Path,
    sig_bin_path: Path,
    cert_path: Path,
    chain_path: Path | None,
    root_ca_path: Path,
    allowed_subjects: list[str],
    allowed_san_uris: list[str],
    work_dir: Path,
    attime_epoch: int | None = None,
) -> None:
    certs = _extract_pem_certs(cert_path)
    leaf_pem = certs[0]
    intermediates = list(certs[1:])
    if chain_path is not None:
        intermediates.extend(_extract_pem_certs(chain_path))

    if 1 + len(intermediates) > MAX_CERT_CHAIN_LEN:
        raise VerificationError(
            f"certificate chain length {1 + len(intermediates)} exceeds maximum {MAX_CERT_CHAIN_LEN}"
        )

    leaf_file = work_dir / "leaf.pem"
    leaf_file.write_text(leaf_pem + "\n", encoding="utf-8")

    # `-purpose codesign -x509_strict` natively enforces CA:FALSE on the leaf,
    # keyUsage permitting digitalSignature, and extendedKeyUsage permitting
    # codeSigning, while `-no-CApath -no-CAstore` prevents any fallback to
    # system trust stores.
    verify_args = [
        "verify",
        "-CAfile",
        str(root_ca_path),
        "-no-CApath",
        "-no-CAstore",
        "-purpose",
        "codesign",
        "-x509_strict",
        "-check_ss_sig",
    ]
    if attime_epoch is not None:
        verify_args.extend(["-attime", str(attime_epoch)])
    if intermediates:
        untrusted_file = work_dir / "untrusted.pem"
        untrusted_file.write_text("\n".join(intermediates) + "\n", encoding="utf-8")
        verify_args.extend(["-untrusted", str(untrusted_file)])
    verify_args.append(str(leaf_file))

    verify_res = _run_openssl(verify_args)
    if verify_res.returncode != 0:
        detail = verify_res.stderr.strip() or verify_res.stdout.strip()
        raise VerificationError(f"X.509 certificate chain verification failed: {detail}")

    if allowed_subjects:
        subject_rfc2253, cns = _parse_subject_and_cns(leaf_file)
        matched = False
        for allowed in allowed_subjects:
            if "=" in allowed:
                # Exact full RFC 2253 subject DN match
                if allowed == subject_rfc2253:
                    matched = True
                    break
            else:
                # Bare CN match requires an unambiguous single CN attribute
                if len(cns) == 1 and cns[0] == allowed:
                    matched = True
                    break
        if not matched:
            raise VerificationError(
                f"leaf certificate subject '{subject_rfc2253}' not in allowedLeafSubjects"
            )

    if allowed_san_uris:
        der_res = _run_openssl(
            ["x509", "-in", str(leaf_file), "-outform", "DER"], binary=True
        )
        if der_res.returncode != 0 or not der_res.stdout:
            raise VerificationError("failed to export leaf certificate DER for SAN check")
        san_uris = _extract_san_uris_from_der(der_res.stdout)
        if not any(uri in allowed_san_uris for uri in san_uris):
            raise VerificationError(
                f"leaf certificate SAN URIs {san_uris!r} do not match allowedLeafSanUris"
            )

    pubkey_file = work_dir / "leaf.pub"
    pub_res = _run_openssl(["x509", "-in", str(leaf_file), "-pubkey", "-noout"])
    if pub_res.returncode != 0 or not pub_res.stdout.strip():
        raise VerificationError(
            f"failed to extract leaf public key: {pub_res.stderr.strip()}"
        )
    pubkey_file.write_text(pub_res.stdout, encoding="utf-8")

    if not _verify_signature_with_pubkey(manifest_path, sig_bin_path, pubkey_file):
        raise VerificationError("detached signature verification failed against leaf cert")


def _verify_pinned_pubkeys(
    manifest_path: Path, sig_bin_path: Path, pubkey_files: list[Path]
) -> None:
    if not pubkey_files:
        raise VerificationError("no pinned public keys configured in trust directory")
    errors: list[str] = []
    for pubkey_path in pubkey_files:
        try:
            if _verify_signature_with_pubkey(manifest_path, sig_bin_path, pubkey_path):
                return
        except VerificationError as exc:
            errors.append(str(exc))
    detail = f" ({'; '.join(errors)})" if errors else ""
    raise VerificationError(
        f"detached signature did not verify against any pinned public key{detail}"
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for k, v in pairs:
        if k in obj:
            raise VerificationError(f"duplicate JSON key in manifest: {k!r}")
        obj[k] = v
    return obj


def _parse_and_validate_manifest(
    manifest_path: Path,
    expected_rev: str,
    expected_attr: str,
    expected_system: str,
    max_age_seconds: int,
    now_utc: datetime,
) -> dict[str, object]:
    if not REV_RE.match(expected_rev):
        raise VerificationError(f"invalid expected rev: {expected_rev!r}")
    if not ATTR_RE.match(expected_attr) or ".." in expected_attr:
        raise VerificationError(f"invalid expected attr: {expected_attr!r}")
    if not SYSTEM_RE.match(expected_system):
        raise VerificationError(f"invalid expected system: {expected_system!r}")

    raw_bytes = _read_bounded_bytes(manifest_path, "manifest")
    try:
        raw = raw_bytes.decode("utf-8")
        data = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerificationError(f"malformed manifest JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise VerificationError("manifest root must be a JSON object")

    schema_version = data.get("schemaVersion")
    if type(schema_version) is not int or schema_version != 1:
        raise VerificationError(f"unsupported schemaVersion: {schema_version!r}")

    rev = data.get("rev")
    if not isinstance(rev, str) or not REV_RE.match(rev):
        raise VerificationError(f"invalid manifest rev: {rev!r}")
    if rev != expected_rev:
        raise VerificationError(
            f"manifest rev mismatch: expected {expected_rev}, got {rev}"
        )

    attr = data.get("attr")
    if not isinstance(attr, str) or not ATTR_RE.match(attr) or ".." in attr:
        raise VerificationError(f"invalid manifest attr: {attr!r}")
    if attr != expected_attr:
        raise VerificationError(
            f"manifest attr mismatch: expected {expected_attr}, got {attr}"
        )

    system = data.get("system")
    if not isinstance(system, str) or not SYSTEM_RE.match(system):
        raise VerificationError(f"invalid manifest system: {system!r}")
    if system != expected_system:
        raise VerificationError(
            f"manifest system mismatch: expected {expected_system}, got {system}"
        )

    store_path = data.get("storePath")
    if not isinstance(store_path, str) or not STORE_PATH_RE.match(store_path):
        raise VerificationError(f"invalid manifest storePath: {store_path!r}")

    timestamp = data.get("timestamp")
    if not isinstance(timestamp, str) or not RFC3339_RE.match(timestamp):
        raise VerificationError(f"invalid RFC 3339 timestamp: {timestamp!r}")
    try:
        parsed_ts = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VerificationError(f"unparseable timestamp {timestamp!r}: {exc}") from exc
    if parsed_ts.tzinfo is None:
        raise VerificationError("timestamp must include UTC or timezone offset")
    parsed_utc = parsed_ts.astimezone(timezone.utc)

    age = (now_utc - parsed_utc).total_seconds()
    if age < -MAX_FUTURE_SKEW_SECONDS:
        raise VerificationError(
            f"manifest timestamp {timestamp} is too far in the future"
        )
    if max_age_seconds > 0 and age > max_age_seconds:
        raise VerificationError(
            f"manifest expired: age {int(age)}s exceeds maxAgeSeconds {max_age_seconds}s"
        )

    raw_outputs = data.get("outputs")
    validated_outputs: dict[str, str] = {}
    if raw_outputs is not None:
        if not isinstance(raw_outputs, dict):
            raise VerificationError("manifest outputs must be an object when present")
        for key, value in raw_outputs.items():
            if not isinstance(key, str) or not OUTPUT_KEY_RE.match(key):
                raise VerificationError(f"invalid output key: {key!r}")
            if not isinstance(value, str) or not STORE_PATH_RE.match(value):
                raise VerificationError(
                    f"invalid output storePath for {key!r}: {value!r}"
                )
            validated_outputs[key] = value

    return {
        "schemaVersion": 1,
        "rev": rev,
        "attr": attr,
        "system": system,
        "storePath": store_path,
        "timestamp": timestamp,
        "outputs": validated_outputs,
    }


def verify_manifest(
    *,
    manifest_path: Path,
    sig_path: Path,
    trust_dir: Path,
    expected_rev: str,
    expected_attr: str,
    expected_system: str,
    cert_path: Path | None = None,
    chain_path: Path | None = None,
    allowed_subjects: list[str] | None = None,
    allowed_san_uris: list[str] | None = None,
    max_age_seconds: int = 0,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    if type(max_age_seconds) is not int or max_age_seconds < 0:
        raise VerificationError(f"invalid maxAgeSeconds: {max_age_seconds!r}")
    if not manifest_path.is_file():
        raise VerificationError(f"missing manifest file: {manifest_path}")
    if not sig_path.is_file():
        raise VerificationError(f"missing signature file: {sig_path}")
    if cert_path is not None and not cert_path.is_file():
        raise VerificationError(f"missing certificate file: {cert_path}")
    if chain_path is not None and not chain_path.is_file():
        raise VerificationError(f"missing chain file: {chain_path}")

    # Enforce manifest file size before passing to openssl
    _read_bounded_bytes(manifest_path, "manifest")

    root_ca_path = trust_dir / "root-ca.pem"
    has_root_ca = root_ca_path.is_file()
    pubkeys_dir = trust_dir / "pubkeys"
    pubkey_files = (
        sorted(p for p in pubkeys_dir.glob("*.pem") if p.is_file())
        if pubkeys_dir.is_dir()
        else []
    )

    if not has_root_ca and not pubkey_files:
        raise VerificationError(f"no trust anchors found in {trust_dir}")

    sig_bytes = _decode_signature(sig_path)
    attime_epoch = int(now_utc.timestamp()) if now_utc is not None else None

    with tempfile.TemporaryDirectory(prefix="ks-home-verify-") as td:
        work_dir = Path(td)
        sig_bin_path = work_dir / "manifest.sig.bin"
        sig_bin_path.write_bytes(sig_bytes)

        if cert_path is not None:
            if not has_root_ca:
                raise VerificationError(
                    "certificate provided but no root-ca.pem trust anchor is configured"
                )
            _verify_x509_chain(
                manifest_path=manifest_path,
                sig_bin_path=sig_bin_path,
                cert_path=cert_path,
                chain_path=chain_path,
                root_ca_path=root_ca_path,
                allowed_subjects=allowed_subjects or [],
                allowed_san_uris=allowed_san_uris or [],
                work_dir=work_dir,
                attime_epoch=attime_epoch,
            )
            verification_mode = "root-ca"
        elif pubkey_files:
            if allowed_subjects or allowed_san_uris:
                raise VerificationError(
                    "leaf certificate is required when allowedLeafSubjects or allowedLeafSanUris is configured"
                )
            _verify_pinned_pubkeys(manifest_path, sig_bin_path, pubkey_files)
            verification_mode = "cosign-pub"
        else:
            raise VerificationError(
                "root-ca trust anchor is configured but no leaf certificate was provided"
            )

    verified = _parse_and_validate_manifest(
        manifest_path=manifest_path,
        expected_rev=expected_rev,
        expected_attr=expected_attr,
        expected_system=expected_system,
        max_age_seconds=max_age_seconds,
        now_utc=now_utc or datetime.now(timezone.utc),
    )
    verified["verificationMode"] = verification_mode
    return verified


def _load_policy_from_defaults(defaults_path: Path) -> tuple[list[str], list[str], int]:
    if not defaults_path.is_file():
        raise VerificationError(f"missing defaults JSON file: {defaults_path}")
    raw_bytes = _read_bounded_bytes(defaults_path, "defaults JSON")
    try:
        defaults = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerificationError(f"invalid defaults JSON: {exc}") from exc
    if not isinstance(defaults, dict):
        raise VerificationError("defaults JSON root must be an object")
    sc = defaults.get("signedCache")
    if not isinstance(sc, dict):
        raise VerificationError("defaults JSON missing signedCache object")

    raw_subjects = sc.get("allowedLeafSubjects", [])
    if not isinstance(raw_subjects, list) or not all(isinstance(x, str) for x in raw_subjects):
        raise VerificationError("signedCache.allowedLeafSubjects must be a list of strings")

    raw_san_uris = sc.get("allowedLeafSanUris", [])
    if not isinstance(raw_san_uris, list) or not all(isinstance(x, str) for x in raw_san_uris):
        raise VerificationError("signedCache.allowedLeafSanUris must be a list of strings")

    raw_max_age = sc.get("maxAgeSeconds", 0)
    if type(raw_max_age) is not int or raw_max_age < 0:
        raise VerificationError(
            f"signedCache.maxAgeSeconds must be a non-negative integer, got {raw_max_age!r}"
        )
    return list(raw_subjects), list(raw_san_uris), raw_max_age


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ks-home-verify-manifest",
        description="Verify a signed Keystone Home Manager channel manifest offline.",
    )
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--signature", required=True, type=Path)
    parser.add_argument("--cert", type=Path, default=None)
    parser.add_argument("--chain", type=Path, default=None)
    parser.add_argument("--trust-dir", required=True, type=Path)
    parser.add_argument("--rev", required=True)
    parser.add_argument("--attr", required=True)
    parser.add_argument("--system", required=True)
    parser.add_argument("--defaults-json", type=Path, default=None)
    parser.add_argument("--max-age-seconds", type=int, default=None)
    parser.add_argument("--allowed-subject", action="append", default=None)
    parser.add_argument("--allowed-san-uri", action="append", default=None)
    args = parser.parse_args(argv)

    try:
        allowed_subjects: list[str] = []
        allowed_san_uris: list[str] = []
        max_age_seconds = 0

        if args.defaults_json is not None:
            allowed_subjects, allowed_san_uris, max_age_seconds = _load_policy_from_defaults(
                args.defaults_json
            )

        if args.allowed_subject is not None:
            allowed_subjects = args.allowed_subject
        if args.allowed_san_uri is not None:
            allowed_san_uris = args.allowed_san_uri
        if args.max_age_seconds is not None:
            if args.max_age_seconds < 0:
                raise VerificationError("--max-age-seconds must be non-negative")
            max_age_seconds = args.max_age_seconds

        result = verify_manifest(
            manifest_path=args.manifest,
            sig_path=args.signature,
            cert_path=args.cert,
            chain_path=args.chain,
            trust_dir=args.trust_dir,
            expected_rev=args.rev,
            expected_attr=args.attr,
            expected_system=args.system,
            allowed_subjects=allowed_subjects,
            allowed_san_uris=allowed_san_uris,
            max_age_seconds=max_age_seconds,
        )
    except VerificationError as exc:
        print(f"ks-home-verify-manifest: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
