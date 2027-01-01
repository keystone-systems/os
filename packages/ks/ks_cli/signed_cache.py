"""Offline-verified signed OS channel cache for zero-eval `ks update`.

Resolves pre-built `nixosConfigurations.<host>.config.system.build.toplevel`
store paths from `<channelUrl>/<system>/<host>/<rev>/manifest.json` without
invoking local `nix eval` or `nix build`, while failing closed on any
cryptographic, schema, binding, or staleness violation.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("/etc/keystone/os/signed-cache.json")

REV_RE = re.compile(r"^[0-9a-f]{40}\Z")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
SYSTEM_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+\Z")
STORE_PATH_RE = re.compile(r"^/nix/store/[0-9a-df-np-sv-z]{32}-[A-Za-z0-9._+-]+\Z")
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
HTTP_TIMEOUT_SECONDS = 15
SAN_OID_DER = b"\x06\x03\x55\x1d\x11"


class SignedCacheVerificationError(RuntimeError):
    """Fail-closed error when a signed OS channel manifest is present but invalid."""


def _run_openssl(args: list[str], *, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["openssl", *args],
            capture_output=True,
            text=not binary,
            check=False,
        )
    except OSError as exc:
        raise SignedCacheVerificationError(f"failed to invoke openssl: {exc}") from exc


def _decode_signature(raw_bytes: bytes) -> bytes:
    try:
        raw_text = raw_bytes.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise SignedCacheVerificationError(f"signature is not valid ASCII: {exc}") from exc
    if not raw_text:
        raise SignedCacheVerificationError("signature is empty")
    try:
        sig_bytes = base64.b64decode("".join(raw_text.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignedCacheVerificationError(f"signature is not valid base64: {exc}") from exc
    if not sig_bytes:
        raise SignedCacheVerificationError("decoded signature is empty")
    return sig_bytes


def _classify_pubkey(pubkey_path: Path) -> str:
    res = _run_openssl(["pkey", "-pubin", "-in", str(pubkey_path), "-text", "-noout"])
    if res.returncode != 0:
        raise SignedCacheVerificationError(
            f"invalid public key {pubkey_path.name}: {res.stderr.strip()}"
        )
    text = res.stdout
    if "ED25519 Public-Key:" in text:
        return "ed25519"
    if "Public-Key: (256 bit)" in text and "ASN1 OID: prime256v1" in text:
        return "ecdsa-p256"
    raise SignedCacheVerificationError(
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


def _read_der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset >= len(data):
        raise SignedCacheVerificationError("truncated ASN.1 DER structure")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise SignedCacheVerificationError("truncated ASN.1 DER length")
    first_len = data[offset]
    offset += 1
    if first_len < 0x80:
        length = first_len
    else:
        num_octets = first_len & 0x7F
        if num_octets == 0 or num_octets > 4 or offset + num_octets > len(data):
            raise SignedCacheVerificationError("invalid ASN.1 DER length encoding")
        length = int.from_bytes(data[offset : offset + num_octets], "big")
        offset += num_octets
    end = offset + length
    if end > len(data):
        raise SignedCacheVerificationError("ASN.1 DER value exceeds buffer")
    return tag, data[offset:end], end


def _extract_san_uris_from_der(cert_der: bytes) -> list[str]:
    tag, cert_seq, _ = _read_der_tlv(cert_der, 0)
    if tag != 0x30:
        raise SignedCacheVerificationError("leaf certificate DER is not a SEQUENCE")
    tag, tbs, _ = _read_der_tlv(cert_seq, 0)
    if tag != 0x30:
        raise SignedCacheVerificationError("tbsCertificate DER is not a SEQUENCE")

    pos = 0
    extensions_seq: bytes | None = None
    while pos < len(tbs):
        child_tag, child_val, pos = _read_der_tlv(tbs, pos)
        if child_tag == 0xA3:
            ext_tag, extensions_seq, _ = _read_der_tlv(child_val, 0)
            if ext_tag != 0x30:
                raise SignedCacheVerificationError("X.509 extensions field is not a SEQUENCE")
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
        next_tag, next_val, inner_pos = _read_der_tlv(ext_val, inner_pos)
        if next_tag == 0x01:
            next_tag, next_val, _ = _read_der_tlv(ext_val, inner_pos)
        if next_tag != 0x04:
            raise SignedCacheVerificationError("subjectAltName extnValue is not an OCTET STRING")
        gn_tag, gn_seq, _ = _read_der_tlv(next_val, 0)
        if gn_tag != 0x30:
            raise SignedCacheVerificationError("GeneralNames is not a SEQUENCE")
        gn_pos = 0
        while gn_pos < len(gn_seq):
            item_tag, item_val, gn_pos = _read_der_tlv(gn_seq, gn_pos)
            if item_tag == 0x86:
                try:
                    uris.append(item_val.decode("ascii"))
                except UnicodeDecodeError as exc:
                    raise SignedCacheVerificationError(
                        f"non-ASCII URI in SAN extension: {exc}"
                    ) from exc
    return uris


def _split_rfc2253_unescaped(text: str, delimiter: str) -> list[str]:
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
        raise SignedCacheVerificationError(
            f"failed to parse leaf certificate subject: {res.stderr.strip()}"
        )
    subject_line = res.stdout.strip()
    subject_rfc2253 = (
        subject_line[len("subject=") :].strip()
        if subject_line.startswith("subject=")
        else subject_line
    )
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
    *,
    manifest_path: Path,
    sig_bin_path: Path,
    cert_bytes: bytes,
    chain_bytes: bytes | None,
    root_ca_path: Path,
    allowed_subjects: list[str],
    allowed_san_uris: list[str],
    work_dir: Path,
) -> None:
    try:
        certs = PEM_CERT_RE.findall(cert_bytes.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise SignedCacheVerificationError(f"invalid UTF-8 in certificate: {exc}") from exc
    if not certs:
        raise SignedCacheVerificationError("no PEM certificates found in manifest.json.cert")

    leaf_pem = certs[0]
    intermediates = list(certs[1:])
    if chain_bytes is not None:
        try:
            intermediates.extend(PEM_CERT_RE.findall(chain_bytes.decode("utf-8")))
        except UnicodeDecodeError as exc:
            raise SignedCacheVerificationError(f"invalid UTF-8 in chain: {exc}") from exc

    if 1 + len(intermediates) > MAX_CERT_CHAIN_LEN:
        raise SignedCacheVerificationError(
            f"certificate chain length {1 + len(intermediates)} exceeds maximum {MAX_CERT_CHAIN_LEN}"
        )

    leaf_file = work_dir / "leaf.pem"
    leaf_file.write_text(leaf_pem + "\n", encoding="utf-8")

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
    if intermediates:
        untrusted_file = work_dir / "untrusted.pem"
        untrusted_file.write_text("\n".join(intermediates) + "\n", encoding="utf-8")
        verify_args.extend(["-untrusted", str(untrusted_file)])
    verify_args.append(str(leaf_file))

    verify_res = _run_openssl(verify_args)
    if verify_res.returncode != 0:
        detail = verify_res.stderr.strip() or verify_res.stdout.strip()
        raise SignedCacheVerificationError(
            f"X.509 certificate chain verification failed: {detail}"
        )

    if allowed_subjects:
        subject_rfc2253, cns = _parse_subject_and_cns(leaf_file)
        matched = any(
            (allowed == subject_rfc2253)
            if "=" in allowed
            else (len(cns) == 1 and cns[0] == allowed)
            for allowed in allowed_subjects
        )
        if not matched:
            raise SignedCacheVerificationError(
                f"leaf certificate subject '{subject_rfc2253}' not in allowedLeafSubjects"
            )

    if allowed_san_uris:
        der_res = _run_openssl(
            ["x509", "-in", str(leaf_file), "-outform", "DER"], binary=True
        )
        if der_res.returncode != 0 or not der_res.stdout:
            raise SignedCacheVerificationError("failed to export leaf certificate DER")
        san_uris = _extract_san_uris_from_der(der_res.stdout)
        if not any(uri in allowed_san_uris for uri in san_uris):
            raise SignedCacheVerificationError(
                f"leaf certificate SAN URIs {san_uris!r} do not match allowedLeafSanUris"
            )

    pubkey_file = work_dir / "leaf.pub"
    pub_res = _run_openssl(["x509", "-in", str(leaf_file), "-pubkey", "-noout"])
    if pub_res.returncode != 0 or not pub_res.stdout.strip():
        raise SignedCacheVerificationError("failed to extract leaf public key")
    pubkey_file.write_text(pub_res.stdout, encoding="utf-8")

    if not _verify_signature_with_pubkey(manifest_path, sig_bin_path, pubkey_file):
        raise SignedCacheVerificationError(
            "detached signature verification failed against leaf cert"
        )


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for k, v in pairs:
        if k in obj:
            raise SignedCacheVerificationError(f"duplicate JSON key in manifest: {k!r}")
        obj[k] = v
    return obj


def _http_get_bounded(url: str) -> tuple[int, bytes]:
    """Return (status_code, body). Returns (0, b'') on pre-response connectivity error."""
    req = urllib.request.Request(url, headers={"User-Agent": "ks-os-signed-cache/1"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            data = resp.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                raise SignedCacheVerificationError(
                    f"channel response {url} exceeds {MAX_FILE_BYTES} bytes"
                )
            return resp.status, data
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, b""
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b""


def _resolve_clean_git_rev(repo_root: Path) -> str | None:
    try:
        inside = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
        )
        if inside.returncode != 0:
            return None
        status = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
        if status.returncode != 0 or status.stdout.strip():
            return None
        rev = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        sha = rev.stdout.strip()
        return sha if rev.returncode == 0 and REV_RE.match(sha) else None
    except OSError:
        return None


def _config_path(config_path: Path | None) -> Path:
    return config_path or Path(
        os.environ.get("KS_OS_SIGNED_CACHE_CONFIG", str(DEFAULT_CONFIG_PATH))
    )


def _read_config(cfg_file: Path) -> dict | None:
    if not cfg_file.is_file():
        return None
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SignedCacheVerificationError(f"invalid signed OS cache config {cfg_file}: {exc}") from exc
    return cfg if isinstance(cfg, dict) and cfg.get("enable") else None


def _substituter(cfg: dict) -> str:
    substituter = cfg.get("substituter")
    if not isinstance(substituter, str) or not substituter:
        raise SignedCacheVerificationError("signedCache.substituter is missing")
    return substituter


def _realize(store_path: str, substituter: str) -> None:
    if Path(store_path).exists():
        return
    copy_res = subprocess.run(
        ["nix", "copy", "--option", "require-sigs", "true", "--from", substituter, "--", store_path],
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if copy_res.returncode != 0:
        raise SignedCacheVerificationError(
            f"nix copy --option require-sigs true failed for {store_path} from {substituter}"
        )


def realize_os_closure(store_path: str, *, config_path: Path | None = None) -> None:
    """Import an exact path previously returned by resolve_os_closure."""
    cfg = _read_config(_config_path(config_path))
    if cfg is None:
        raise SignedCacheVerificationError("signed OS cache was disabled after verification")
    _realize(store_path, _substituter(cfg))


def resolve_os_closure(
    *,
    repo_root: Path,
    host: str,
    config_path: Path | None = None,
    realize: bool = True,
) -> str | None:
    """Attempt zero-eval OS closure resolution via the signed OS cache channel.

    Returns:
      - verified `/nix/store/...` toplevel path on signed cache hit (substituted
        if absent locally, unless `realize=False`)
      - `None` on disabled config, dirty checkout, HTTP 404 miss, or unreachable
        channel (caller falls back cleanly to local `nix build`)

    Raises:
      - `SignedCacheVerificationError` on ANY tamper, signature, CA, schema,
        binding, staleness, or substitution failure (caller MUST fail closed).
    """
    cfg = _read_config(_config_path(config_path))
    if cfg is None:
        return None

    channel_url = cfg.get("channelUrl")
    substituter = _substituter(cfg)
    system = cfg.get("system")
    trust_dir = Path(cfg.get("trustDir") or "/etc/keystone/os/trust")
    allowed_subjects = cfg.get("allowedLeafSubjects") or []
    allowed_san_uris = cfg.get("allowedLeafSanUris") or []
    max_age_seconds = cfg.get("maxAgeSeconds", 0)

    if not isinstance(channel_url, str) or not channel_url:
        raise SignedCacheVerificationError("signedCache.channelUrl is missing")
    if not isinstance(system, str) or not SYSTEM_RE.match(system):
        raise SignedCacheVerificationError(f"invalid signedCache.system: {system!r}")
    if not HOST_RE.match(host) or ".." in host:
        raise SignedCacheVerificationError(f"unsafe host name for signed cache lookup: {host!r}")
    if type(max_age_seconds) is not int or max_age_seconds < 0:
        raise SignedCacheVerificationError(f"invalid maxAgeSeconds: {max_age_seconds!r}")

    rev = _resolve_clean_git_rev(repo_root)
    if rev is None:
        return None

    base_url = f"{channel_url.rstrip('/')}/{system}/{host}/{rev}"
    status, manifest_bytes = _http_get_bounded(f"{base_url}/manifest.json")
    if status in (0, 404):
        print(
            f"{host}: signed OS cache miss for {host}@{rev[:8]} (HTTP {status}); falling back to local build",
            file=sys.stderr,
            flush=True,
        )
        return None
    if status != 200:
        raise SignedCacheVerificationError(
            f"unexpected HTTP {status} fetching {base_url}/manifest.json"
        )

    sig_status, sig_bytes_raw = _http_get_bounded(f"{base_url}/manifest.json.sig")
    if sig_status != 200:
        raise SignedCacheVerificationError(
            f"signed OS manifest present without signature (HTTP {sig_status})"
        )
    sig_bytes = _decode_signature(sig_bytes_raw)

    root_ca_path = trust_dir / "root-ca.pem"
    has_root_ca = root_ca_path.is_file()
    pubkeys_dir = trust_dir / "pubkeys"
    pubkey_files = (
        sorted(p for p in pubkeys_dir.glob("*.pem") if p.is_file())
        if pubkeys_dir.is_dir()
        else []
    )
    if not has_root_ca and not pubkey_files:
        raise SignedCacheVerificationError(f"no trust anchors found in {trust_dir}")

    cert_bytes: bytes | None = None
    chain_bytes: bytes | None = None
    if has_root_ca:
        cert_status, raw_cert = _http_get_bounded(f"{base_url}/manifest.json.cert")
        if cert_status == 200:
            cert_bytes = raw_cert
            chain_status, raw_chain = _http_get_bounded(f"{base_url}/manifest.json.chain")
            if chain_status == 200:
                chain_bytes = raw_chain
            elif chain_status != 404:
                raise SignedCacheVerificationError(
                    f"unexpected HTTP {chain_status} fetching manifest.json.chain"
                )
        elif cert_status != 404:
            raise SignedCacheVerificationError(
                f"unexpected HTTP {cert_status} fetching manifest.json.cert"
            )

    with tempfile.TemporaryDirectory(prefix="ks-os-verify-") as td:
        work_dir = Path(td)
        manifest_path = work_dir / "manifest.json"
        sig_bin_path = work_dir / "manifest.sig.bin"
        manifest_path.write_bytes(manifest_bytes)
        sig_bin_path.write_bytes(sig_bytes)

        if cert_bytes is not None:
            _verify_x509_chain(
                manifest_path=manifest_path,
                sig_bin_path=sig_bin_path,
                cert_bytes=cert_bytes,
                chain_bytes=chain_bytes,
                root_ca_path=root_ca_path,
                allowed_subjects=[str(s) for s in allowed_subjects],
                allowed_san_uris=[str(u) for u in allowed_san_uris],
                work_dir=work_dir,
            )
        elif pubkey_files:
            if allowed_subjects or allowed_san_uris:
                raise SignedCacheVerificationError(
                    "manifest.json.cert is required when allowedLeafSubjects or allowedLeafSanUris is configured"
                )
            errors: list[str] = []
            verified = False
            for pk in pubkey_files:
                try:
                    if _verify_signature_with_pubkey(manifest_path, sig_bin_path, pk):
                        verified = True
                        break
                except SignedCacheVerificationError as exc:
                    errors.append(str(exc))
            if not verified:
                detail = f" ({'; '.join(errors)})" if errors else ""
                raise SignedCacheVerificationError(
                    f"detached signature did not verify against any pinned public key{detail}"
                )
        else:
            raise SignedCacheVerificationError(
                "root-ca trust anchor configured but manifest.json.cert was not found"
            )

    try:
        data = json.loads(
            manifest_bytes.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SignedCacheVerificationError(f"malformed manifest JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise SignedCacheVerificationError("manifest root must be a JSON object")
    if type(data.get("schemaVersion")) is not int or data["schemaVersion"] != 1:
        raise SignedCacheVerificationError(f"unsupported schemaVersion: {data.get('schemaVersion')!r}")
    if data.get("rev") != rev:
        raise SignedCacheVerificationError(f"manifest rev mismatch: expected {rev}, got {data.get('rev')!r}")
    if data.get("attr") != host:
        raise SignedCacheVerificationError(f"manifest attr mismatch: expected {host}, got {data.get('attr')!r}")
    if data.get("system") != system:
        raise SignedCacheVerificationError(f"manifest system mismatch: expected {system}, got {data.get('system')!r}")

    store_path = data.get("storePath")
    if not isinstance(store_path, str) or not STORE_PATH_RE.match(store_path):
        raise SignedCacheVerificationError(f"invalid manifest storePath: {store_path!r}")

    timestamp = data.get("timestamp")
    if not isinstance(timestamp, str) or not RFC3339_RE.match(timestamp):
        raise SignedCacheVerificationError(f"invalid RFC 3339 timestamp: {timestamp!r}")
    try:
        parsed_ts = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SignedCacheVerificationError(f"unparseable timestamp {timestamp!r}: {exc}") from exc
    if parsed_ts.tzinfo is None:
        raise SignedCacheVerificationError("timestamp must include UTC or timezone offset")
    age = (datetime.now(timezone.utc) - parsed_ts.astimezone(timezone.utc)).total_seconds()
    if age < -MAX_FUTURE_SKEW_SECONDS:
        raise SignedCacheVerificationError(f"manifest timestamp {timestamp} is too far in the future")
    if max_age_seconds > 0 and age > max_age_seconds:
        raise SignedCacheVerificationError(
            f"manifest expired: age {int(age)}s exceeds maxAgeSeconds {max_age_seconds}s"
        )

    if realize:
        _realize(store_path, substituter)

    if realize:
        print(
            f"{host}: resolved OS closure from signed cache ({store_path}, zero-eval)",
            file=sys.stderr,
            flush=True,
        )
    return store_path
