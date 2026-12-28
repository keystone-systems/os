#!/usr/bin/env python3
"""Multi-PCR TPM 2.0 quote & Prometheus textfile receipt helper for Keystone OS.

Supports signing and verifying TPM 2.0 quotes at selectable PCR profiles
(`public-7-11`, `essential`, `hardened`) bound to `sha256(nonce || manifest)`
and emitting low-cardinality Prometheus textfile gauges compatible with
`keystone-trust-collector` and `ks/services/services/host-trust/`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PCR_PROFILES: dict[str, tuple[int, ...]] = {
    "public-7-11": (7, 11),
    "essential": (1, 7, 15),
    "hardened": (0, 1, 2, 7, 11, 15),
}


def compute_qualification(manifest_path: Path, nonce: str) -> tuple[str, bytes]:
    """Compute manifest SHA-256 hex and 32-byte TPM extraData = sha256(nonce || manifest_sha256)."""
    manifest_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    qual = hashlib.sha256(f"{nonce}:{manifest_digest}".encode()).digest()
    return manifest_digest, qual


def pcr_list_arg(profile: str) -> str:
    """Return tpm2-tools `--pcr-list` argument for a canonical PCR profile."""
    if profile not in PCR_PROFILES:
        raise ValueError(f"Unknown PCR profile {profile!r}; expected one of {sorted(PCR_PROFILES)}")
    return "sha256:" + ",".join(str(p) for p in PCR_PROFILES[profile])


def quote_manifest(
    *,
    ak_context: str,
    manifest_path: Path,
    nonce: str,
    profile: str,
    tcti: str = "device:/dev/tpmrm0",
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Run `tpm2_quote` for a single PCR profile and return a structured JSON receipt."""
    manifest_sha256, qual_bytes = compute_qualification(manifest_path, nonce)
    pcr_spec = pcr_list_arg(profile)
    with tempfile.TemporaryDirectory(prefix="ks-tpm-quote-") as tmp:
        tmp_path = Path(tmp)
        qual_file = tmp_path / "qual.bin"
        msg_file = tmp_path / "quote.msg"
        sig_file = tmp_path / "quote.sig"
        pcr_file = tmp_path / "quote.pcrs"
        qual_file.write_bytes(qual_bytes)

        cmd = [
            "tpm2_quote",
            "-T",
            tcti,
            "-c",
            ak_context,
            "-l",
            pcr_spec,
            "-q",
            str(qual_file),
            "-m",
            str(msg_file),
            "-s",
            str(sig_file),
            "-o",
            str(pcr_file),
            "-g",
            "sha256",
        ]
        runner(cmd, check=True, capture_output=True)
        return {
            "schema_version": "ks-tpm-quote-v1",
            "captured_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pcr_profile": profile,
            "pcr_list": pcr_spec,
            "manifest_sha256": manifest_sha256,
            "nonce": nonce,
            "qualification_sha256": qual_bytes.hex(),
            "message_b64": base64.b64encode(msg_file.read_bytes()).decode("ascii"),
            "signature_b64": base64.b64encode(sig_file.read_bytes()).decode("ascii"),
            "pcrs_b64": base64.b64encode(pcr_file.read_bytes()).decode("ascii"),
        }


def verify_receipt(
    *,
    receipt: dict[str, Any],
    ak_pub_path: Path,
    runner: Any = subprocess.run,
) -> bool:
    """Verify a JSON receipt via `tpm2_checkquote`."""
    with tempfile.TemporaryDirectory(prefix="ks-tpm-verify-") as tmp:
        tmp_path = Path(tmp)
        msg_file = tmp_path / "quote.msg"
        sig_file = tmp_path / "quote.sig"
        pcr_file = tmp_path / "quote.pcrs"
        qual_file = tmp_path / "qual.bin"
        msg_file.write_bytes(base64.b64decode(receipt["message_b64"]))
        sig_file.write_bytes(base64.b64decode(receipt["signature_b64"]))
        pcr_file.write_bytes(base64.b64decode(receipt["pcrs_b64"]))
        qual_file.write_bytes(bytes.fromhex(receipt["qualification_sha256"]))

        cmd = [
            "tpm2_checkquote",
            "-u",
            str(ak_pub_path),
            "-m",
            str(msg_file),
            "-s",
            str(sig_file),
            "-f",
            str(pcr_file),
            "-g",
            "sha256",
            "-q",
            str(qual_file),
        ]
        res = runner(cmd, check=False, capture_output=True)
        return res.returncode == 0


def render_prometheus_metrics(results: dict[str, bool], timestamp: int | None = None) -> str:
    """Render low-cardinality Prometheus textfile metrics per PCR profile."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    lines = [
        "# HELP keystone_trust_quote_verified Whether the latest TPM 2.0 quote verified for this PCR profile (1=ok, 0=fail).",
        "# TYPE keystone_trust_quote_verified gauge",
    ]
    for profile in sorted(results):
        val = 1 if results[profile] else 0
        lines.append(f'keystone_trust_quote_verified{{pcr_profile="{profile}"}} {val}')
    lines.extend(
        [
            "# HELP keystone_trust_quote_timestamp_seconds Unix timestamp of the latest TPM 2.0 quote check per PCR profile.",
            "# TYPE keystone_trust_quote_timestamp_seconds gauge",
        ]
    )
    for profile in sorted(results):
        lines.append(f'keystone_trust_quote_timestamp_seconds{{pcr_profile="{profile}"}} {ts}')
    return "\n".join(lines) + "\n"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sign/verify multi-PCR TPM 2.0 receipts and emit Prometheus gauges")
    parser.add_argument("--ak-context", required=True, help="TPM AK handle or context file (e.g. 0x81010002)")
    parser.add_argument("--ak-pub", type=Path, help="AK public key path for immediate tpm2_checkquote verification")
    parser.add_argument("--manifest", type=Path, required=True, help="Experiment manifest or ro-crate-metadata.json")
    parser.add_argument("--nonce", required=True, help="Fresh verifier-issued challenge nonce")
    parser.add_argument(
        "--profiles",
        default="public-7-11",
        help="Comma-separated PCR profiles (public-7-11,essential,hardened)",
    )
    parser.add_argument("--tcti", default="device:/dev/tpmrm0", help="tpm2-tools TCTI string")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory to write JSON receipts")
    parser.add_argument("--prom-out", type=Path, help="Optional Prometheus textfile output path")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    verified: dict[str, bool] = {}

    for profile in profiles:
        receipt = quote_manifest(
            ak_context=args.ak_context,
            manifest_path=args.manifest,
            nonce=args.nonce,
            profile=profile,
            tcti=args.tcti,
        )
        out_file = args.out_dir / f"tpm-quote-{profile}.json"
        out_file.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        if args.ak_pub:
            verified[profile] = verify_receipt(receipt=receipt, ak_pub_path=args.ak_pub)
        else:
            verified[profile] = False

    if args.prom_out:
        tmp_prom = args.prom_out.with_suffix(".prom.tmp")
        tmp_prom.write_text(render_prometheus_metrics(verified), encoding="utf-8")
        tmp_prom.replace(args.prom_out)

    print(json.dumps({"status": "ok", "profiles": verified}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
