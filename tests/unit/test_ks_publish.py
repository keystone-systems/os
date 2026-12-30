"""Unit tests for `ks publish` (zero-SOPS OpenBao publisher) and frozen legacy SOPS gate."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages/ks"))

from ks_cli import publish, secrets, signed_cache  # noqa: E402


def _make_root_and_leaf(tmp: Path, cn: str) -> tuple[Path, Path, Path, Path]:
    root_key = tmp / "root.key"
    root_crt = tmp / "fleet-root-ca.pem"
    leaf_key = tmp / f"{cn}.key"
    leaf_csr = tmp / f"{cn}.csr"
    leaf_crt = tmp / f"{cn}.crt"
    ext = tmp / f"{cn}.ext"
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=codeSigning\n"
        f"subjectAltName=DNS:{cn}\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n",
        encoding="utf-8",
    )
    subprocess.run(["openssl", "ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(root_key)], check=True)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-new",
            "-sha384",
            "-days",
            "3650",
            "-key",
            str(root_key),
            "-out",
            str(root_crt),
            "-subj",
            "/CN=Test Fleet Root CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-addext",
            "subjectKeyIdentifier=hash",
        ],
        check=True,
    )
    subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(leaf_key)], check=True)
    subprocess.run(["openssl", "req", "-new", "-key", str(leaf_key), "-out", str(leaf_csr), "-subj", f"/CN={cn}"], check=True)
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-sha384",
            "-days",
            "30",
            "-in",
            str(leaf_csr),
            "-CA",
            str(root_crt),
            "-CAkey",
            str(root_key),
            "-CAcreateserial",
            "-extfile",
            str(ext),
            "-out",
            str(leaf_crt),
        ],
        check=True,
    )
    return root_crt, leaf_key, leaf_crt, root_crt


class KsPublishTests(unittest.TestCase):
    def test_publish_module_contains_no_sops_code(self) -> None:
        src = (ROOT / "packages/ks/ks_cli/publish.py").read_text(encoding="utf-8")
        self.assertNotIn("import sops", src)
        self.assertNotIn('["sops"', src)
        self.assertNotIn("age-plugin-yubikey", src)

    def test_load_publish_config_reads_fleet_trust_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flake = Path(td)
            (flake / "fleet-trust.json").write_text(
                json.dumps(
                    {
                        "cache": "https://s3.example.com/keystone-cache",
                        "trustedPublicKeys": ["keystone-cache-1:AAAA="],
                        "modes": {"host-a": "switch", "host-b": "boot"},
                        "publish": {
                            "openbaoUrl": "https://openbao.example.com",
                            "rootCaFile": "fleet-root-ca.pem",
                            "kvPath": "platform/keystone-cache",
                            "osChannelSubject": "os-channel.example.com",
                            "homeChannelSubject": "home-channel.example.com",
                            "homeTargets": ["alice@host-a"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg = publish.load_publish_config(flake)
            self.assertEqual(cfg.cache_url, "https://s3.example.com/keystone-cache")
            self.assertEqual(cfg.hosts, ("host-a", "host-b"))
            self.assertEqual(cfg.openbao_url, "https://openbao.example.com")
            self.assertEqual(cfg.kv_path, "platform/keystone-cache")
            self.assertEqual(cfg.os_channel_subject, "os-channel.example.com")
            self.assertEqual(cfg.home_targets, ("alice@host-a",))

    def test_openbao_kv_and_pki_issue_and_offline_verify_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root_crt, leaf_key, leaf_crt, chain_crt = _make_root_and_leaf(tmp, "os-channel.example.com")
            key_pem = leaf_key.read_text(encoding="utf-8")
            cert_pem = leaf_crt.read_text(encoding="utf-8")
            chain_pem = chain_crt.read_text(encoding="utf-8")

            class _MockBao(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    if self.path == "/v1/secret/data/platform/keystone-cache":
                        body = json.dumps(
                            {
                                "data": {
                                    "data": {
                                        "AWS_ACCESS_KEY_ID": "test-ak",
                                        "AWS_SECRET_ACCESS_KEY": "test-sk",
                                        "NIX_CACHE_SIGNING_KEY": "keystone-cache-1:secret",
                                    }
                                }
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:  # noqa: N802
                    if self.path == "/v1/pki_fleet_int/issue/os-channel-signing":
                        body = json.dumps(
                            {
                                "data": {
                                    "private_key": key_pem,
                                    "certificate": cert_pem,
                                    "ca_chain": [chain_pem],
                                }
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

                def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                    return

            server = http.server.HTTPServer(("127.0.0.1", 0), _MockBao)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}"
                creds = publish.load_cache_creds_from_openbao(
                    base, "tok", "platform/keystone-cache", need_nix_signing_key=True, env={}
                )
                self.assertEqual(creds["AWS_ACCESS_KEY_ID"], "test-ak")
                self.assertEqual(creds["NIX_CACHE_SIGNING_KEY"], "keystone-cache-1:secret")

                work = tmp / "work"
                work.mkdir()
                kp, cp, chp = publish.issue_openbao_leaf(
                    base,
                    "tok",
                    pki_role="os-channel-signing",
                    common_name="os-channel.example.com",
                    root_ca_file=root_crt,
                    work_dir=work,
                    prefix="os",
                )
                dry_dir = tmp / "dry"
                manifest_file = publish.sign_and_publish_manifest(
                    kind="os",
                    system="x86_64-linux",
                    attr="host-a",
                    rev="a" * 40,
                    store_path="/nix/store/00000000000000000000000000000000-nixos-system-host-a",
                    key_path=kp,
                    crt_path=cp,
                    chain_path=chp,
                    root_ca_file=root_crt,
                    expected_subject="os-channel.example.com",
                    cache_url="https://s3.example.com/keystone-cache",
                    dry_run_dir=dry_dir,
                )
                self.assertIsInstance(manifest_file, Path)
                assert isinstance(manifest_file, Path)
                self.assertTrue(manifest_file.is_file())
                manifest = json.loads(manifest_file.read_bytes())
                self.assertRegex(manifest["timestamp"], signed_cache.RFC3339_RE)
                self.assertNotIn("publishedAt", manifest)
                self.assertTrue((manifest_file.parent / "manifest.json.sig").is_file())
                self.assertTrue((manifest_file.parent / "manifest.json.cert").is_file())
                self.assertTrue((manifest_file.parent / "manifest.json.chain").is_file())

                # Wrong expected subject must fail closed via signed_cache._verify_x509_chain
                with self.assertRaises(signed_cache.SignedCacheVerificationError):
                    publish.sign_and_publish_manifest(
                        kind="os",
                        system="x86_64-linux",
                        attr="host-a",
                        rev="a" * 40,
                        store_path="/nix/store/00000000000000000000000000000000-nixos-system-host-a",
                        key_path=kp,
                        crt_path=cp,
                        chain_path=chp,
                        root_ca_file=root_crt,
                        expected_subject="home-channel.example.com",
                        cache_url="https://s3.example.com/keystone-cache",
                        dry_run_dir=dry_dir,
                    )
            finally:
                server.shutdown()
                server.server_close()

    def test_legacy_sops_commands_frozen_by_default(self) -> None:
        env_backup = os.environ.pop("KS_LEGACY_SOPS", None)
        try:
            for sub in ("edit", "sync", "rekey"):
                with self.assertRaises(SystemExit) as ctx:
                    secrets.cmd_secrets([sub], lambda: Path("/nonexistent"))
                self.assertEqual(ctx.exception.code, 1)
        finally:
            if env_backup is not None:
                os.environ["KS_LEGACY_SOPS"] = env_backup


if __name__ == "__main__":
    unittest.main()
