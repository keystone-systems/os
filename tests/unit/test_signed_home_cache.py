#!/usr/bin/env python3
"""Sandboxed end-to-end cryptographic & concurrency tests for signed home cache."""

from __future__ import annotations

import base64
import fcntl
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KS_HOME_APPLY_SH = Path(
    os.environ.get("KS_HOME_APPLY_SH", str(ROOT / "modules/os/scripts/ks-home-apply.sh"))
)
KS_VERIFY_PY = Path(
    os.environ.get(
        "KS_VERIFY_PY", str(ROOT / "modules/os/scripts/ks-home-verify-manifest.py")
    )
)

# Valid Nix base32 hashes (alphabet: 0-9, a-d, f-n, p-s, v-z)
FAKE_STORE_PATH_V1 = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-home-manager-generation-v1"
FAKE_STORE_PATH_V2 = "/nix/store/zyxwvsqrpnmkljihgfdcba9876543210-home-manager-generation-v2"
FAKE_SIDECAR_PATH = "/nix/store/11111111111111111111111111111111-hyprland-session-runtime"


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return res


def _gen_ec_key(path: Path) -> None:
    _run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(path)])


def _sign_b64(key_path: Path, data_path: Path) -> str:
    res = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path), str(data_path)],
        capture_output=True,
        check=True,
    )
    return base64.b64encode(res.stdout).decode("ascii") + "\n"


def _build_pki(pki_dir: Path) -> dict[str, Path]:
    """Generate ephemeral Root CA -> Intermediate CA -> Leaf, Expired Leaf, and Rogue CA."""
    pki_dir.mkdir(parents=True, exist_ok=True)

    # 1. Root CA (ECDSA P-256)
    root_key = pki_dir / "root.key"
    root_cert = pki_dir / "root.pem"
    _gen_ec_key(root_key)
    root_cfg = pki_dir / "root.cnf"
    root_cfg.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = Keystone Test Root CA\n"
        "[v3_ca]\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    _run(
        [
            "openssl", "req", "-x509", "-new", "-key", str(root_key),
            "-sha256", "-days", "30", "-config", str(root_cfg),
            "-out", str(root_cert),
        ]
    )

    # 2. Intermediate CA signed by Root CA
    inter_key = pki_dir / "inter.key"
    inter_csr = pki_dir / "inter.csr"
    inter_cert = pki_dir / "inter.pem"
    _gen_ec_key(inter_key)
    _run(
        [
            "openssl", "req", "-new", "-key", str(inter_key),
            "-subj", "/CN=Keystone Test OpenBao Intermediate CA",
            "-out", str(inter_csr),
        ]
    )
    inter_ext = pki_dir / "inter.ext"
    inter_ext.write_text(
        "basicConstraints = critical,CA:TRUE,pathlen:0\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    _run(
        [
            "openssl", "x509", "-req", "-in", str(inter_csr),
            "-CA", str(root_cert), "-CAkey", str(root_key), "-CAcreateserial",
            "-sha256", "-days", "15", "-extfile", str(inter_ext),
            "-out", str(inter_cert),
        ]
    )

    # 3. Valid Leaf Cert signed by Intermediate CA (with CN + SAN URI)
    leaf_key = pki_dir / "leaf.key"
    leaf_csr = pki_dir / "leaf.csr"
    leaf_cert = pki_dir / "leaf.pem"
    leaf_fullchain = pki_dir / "leaf-fullchain.pem"
    _gen_ec_key(leaf_key)
    _run(
        [
            "openssl", "req", "-new", "-key", str(leaf_key),
            "-subj", "/CN=home-channel-signer.example.com",
            "-out", str(leaf_csr),
        ]
    )
    leaf_ext = pki_dir / "leaf.ext"
    leaf_ext.write_text(
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature\n"
        "extendedKeyUsage = codeSigning\n"
        "subjectAltName = URI:https://git.example.com/org/dotfiles\n",
        encoding="utf-8",
    )
    _run(
        [
            "openssl", "x509", "-req", "-in", str(leaf_csr),
            "-CA", str(inter_cert), "-CAkey", str(inter_key), "-CAcreateserial",
            "-sha256", "-days", "7", "-extfile", str(leaf_ext),
            "-out", str(leaf_cert),
        ]
    )
    leaf_fullchain.write_text(
        leaf_cert.read_text(encoding="utf-8") + inter_cert.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 4. Expired Leaf Cert signed by Intermediate CA (using openssl ca with past dates)
    ca_dir = pki_dir / "ca-db"
    (ca_dir / "newcerts").mkdir(parents=True)
    (ca_dir / "index.txt").write_text("", encoding="utf-8")
    (ca_dir / "serial").write_text("1000\n", encoding="utf-8")
    ca_cnf = ca_dir / "ca.cnf"
    ca_cnf.write_text(
        "[ca]\n"
        "default_ca = CA_default\n"
        "[CA_default]\n"
        f"dir = {ca_dir}\n"
        "database = $dir/index.txt\n"
        "new_certs_dir = $dir/newcerts\n"
        "serial = $dir/serial\n"
        f"certificate = {inter_cert}\n"
        f"private_key = {inter_key}\n"
        "default_md = sha256\n"
        "policy = policy_any\n"
        "copy_extensions = none\n"
        "[policy_any]\n"
        "commonName = supplied\n",
        encoding="utf-8",
    )
    expired_cert = pki_dir / "expired-leaf.pem"
    expired_fullchain = pki_dir / "expired-fullchain.pem"
    _run(
        [
            "openssl", "ca", "-batch", "-config", str(ca_cnf),
            "-startdate", "20200101000000Z", "-enddate", "20200102000000Z",
            "-extfile", str(leaf_ext),
            "-in", str(leaf_csr), "-out", str(expired_cert),
        ]
    )
    expired_fullchain.write_text(
        expired_cert.read_text(encoding="utf-8") + inter_cert.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 5. Rogue Root CA + Rogue Leaf
    rogue_root_key = pki_dir / "rogue-root.key"
    rogue_root_cert = pki_dir / "rogue-root.pem"
    _gen_ec_key(rogue_root_key)
    _run(
        [
            "openssl", "req", "-x509", "-new", "-key", str(rogue_root_key),
            "-sha256", "-days", "30", "-config", str(root_cfg),
            "-out", str(rogue_root_cert),
        ]
    )
    rogue_leaf_cert = pki_dir / "rogue-leaf.pem"
    _run(
        [
            "openssl", "x509", "-req", "-in", str(leaf_csr),
            "-CA", str(rogue_root_cert), "-CAkey", str(rogue_root_key), "-CAcreateserial",
            "-sha256", "-days", "7", "-extfile", str(leaf_ext),
            "-out", str(rogue_leaf_cert),
        ]
    )

    # 6. Cosign-compatible OpenBao Transit ECDSA P-256 keypair
    cosign_key = pki_dir / "cosign.key"
    cosign_pub = pki_dir / "cosign.pub"
    _gen_ec_key(cosign_key)
    _run(["openssl", "pkey", "-in", str(cosign_key), "-pubout", "-out", str(cosign_pub)])

    # 7. Ed25519 keypair
    ed25519_key = pki_dir / "ed25519.key"
    ed25519_pub = pki_dir / "ed25519.pub"
    _run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(ed25519_key)])
    _run(["openssl", "pkey", "-in", str(ed25519_key), "-pubout", "-out", str(ed25519_pub)])

    # 8. serverAuth-only TLS leaf cert (must be rejected by -purpose codesign)
    tls_csr = pki_dir / "tls.csr"
    tls_cert = pki_dir / "tls-fullchain.pem"
    _run(
        [
            "openssl", "req", "-new", "-key", str(leaf_key),
            "-subj", "/CN=home-channel-signer.example.com",
            "-out", str(tls_csr),
        ]
    )
    tls_ext = pki_dir / "tls.ext"
    tls_ext.write_text(
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectAltName = URI:https://git.example.com/org/dotfiles\n",
        encoding="utf-8",
    )
    tls_leaf = pki_dir / "tls-leaf.pem"
    _run(
        [
            "openssl", "x509", "-req", "-in", str(tls_csr),
            "-CA", str(inter_cert), "-CAkey", str(inter_key), "-CAcreateserial",
            "-sha256", "-days", "7", "-extfile", str(tls_ext),
            "-out", str(tls_leaf),
        ]
    )
    tls_cert.write_text(
        tls_leaf.read_text(encoding="utf-8") + inter_cert.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 9. Spoofed DN & comma-in-SAN leaf cert (must be rejected by RFC2253 + DER SAN checks)
    spoof_csr = pki_dir / "spoof.csr"
    spoof_leaf = pki_dir / "spoof-leaf.pem"
    spoof_fullchain = pki_dir / "spoof-fullchain.pem"
    _run(
        [
            "openssl", "req", "-new", "-key", str(leaf_key),
            "-subj", "/O=Evil,CN=home-channel-signer.example.com/CN=attacker.example.com",
            "-out", str(spoof_csr),
        ]
    )
    spoof_ext = pki_dir / "spoof.ext"
    spoof_ext.write_text(
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature\n"
        "extendedKeyUsage = codeSigning\n"
        "subjectAltName = @san_section\n"
        "[san_section]\n"
        "URI.1 = https://evil.example/?x=1,URI:https://git.example.com/org/dotfiles\n",
        encoding="utf-8",
    )
    _run(
        [
            "openssl", "x509", "-req", "-in", str(spoof_csr),
            "-CA", str(inter_cert), "-CAkey", str(inter_key), "-CAcreateserial",
            "-sha256", "-days", "7", "-extfile", str(spoof_ext),
            "-out", str(spoof_leaf),
        ]
    )
    spoof_fullchain.write_text(
        spoof_leaf.read_text(encoding="utf-8") + inter_cert.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    return {
        "root_cert": root_cert,
        "inter_cert": inter_cert,
        "leaf_key": leaf_key,
        "leaf_cert": leaf_cert,
        "leaf_fullchain": leaf_fullchain,
        "expired_fullchain": expired_fullchain,
        "rogue_leaf_cert": rogue_leaf_cert,
        "cosign_key": cosign_key,
        "cosign_pub": cosign_pub,
        "ed25519_key": ed25519_key,
        "ed25519_pub": ed25519_pub,
        "tls_fullchain": tls_cert,
        "spoof_fullchain": spoof_fullchain,
    }


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class _ChannelServer:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        handler = lambda *a, **kw: _QuietHandler(*a, directory=str(root_dir), **kw)
        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_ChannelServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class SignedHomeCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ks-signed-home-test-"))
        self.pki = _build_pki(self.tmp / "pki")
        self.channel_dir = self.tmp / "channel"
        self.channel_dir.mkdir()
        self.server = _ChannelServer(self.channel_dir)
        self.server.__enter__()

        self.home_dir = Path(
            os.environ.get("KS_TEST_HOME_DIR", str(self.tmp / "home-alice"))
        )
        self.home_dir.mkdir(parents=True, exist_ok=True)
        (self.home_dir / ".local/state/nix/profiles").mkdir(parents=True, exist_ok=True)

        self.cfg_dir = self.tmp / "etc-keystone-home"
        (self.cfg_dir / "trust/pubkeys").mkdir(parents=True)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log_dir = self.tmp / "logs"
        self.log_dir.mkdir()

        # Real Home Manager activation package if supplied by Nix sandbox, else synthetic
        self.act_v1 = os.environ.get("KS_TEST_ACT_V1")
        self.act_v2 = os.environ.get("KS_TEST_ACT_V2")
        if not self.act_v1:
            self.act_v1 = FAKE_STORE_PATH_V1
        if not self.act_v2:
            self.act_v2 = FAKE_STORE_PATH_V2

        # Clean git repo representing a user's personal dotfiles flake
        self.repo_dir = self.tmp / "dotfiles"
        self.repo_dir.mkdir()
        _run(["git", "init", "-q"], cwd=self.repo_dir)
        _run(["git", "config", "user.email", "alice@example.com"], cwd=self.repo_dir)
        _run(["git", "config", "user.name", "Alice"], cwd=self.repo_dir)
        (self.repo_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
        _run(["git", "add", "flake.nix"], cwd=self.repo_dir)
        _run(["git", "commit", "-q", "-m", "initial"], cwd=self.repo_dir)
        self.rev = _run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir).stdout.strip()

        self._write_shims()
        self._write_config()

    def tearDown(self) -> None:
        self.server.__exit__(None, None, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_shims(self) -> None:
        bash_bin = shutil.which("bash") or "/bin/bash"
        real_id = shutil.which("id") or "/usr/bin/id"

        # Verifier wrapper on PATH (mirrors NixOS runtimeInputs packaging)
        verify_shim = self.bin_dir / "ks-home-verify-manifest"
        verify_shim.write_text(
            f"#!{bash_bin}\n"
            f'exec "{sys.executable}" "{KS_VERIFY_PY}" "$@"\n',
            encoding="utf-8",
        )
        verify_shim.chmod(0o755)

        # id shim so tests run as `alice`
        id_shim = self.bin_dir / "id"
        id_shim.write_text(
            f"#!{bash_bin}\n"
            'case "${1:-}" in\n'
            '  -un) printf "%s\\n" "${KS_TEST_CALLER:-alice}" ;;\n'
            '  -u)  printf "%s\\n" "${KS_TEST_UID:-1000}" ;;\n'
            f'  *)   exec "{real_id}" "$@" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        id_shim.chmod(0o755)

        for shim in ("nix-env", "nix-build", "nix-store"):
            p = self.bin_dir / shim
            p.write_text(f"#!{bash_bin}\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)

        # nix shim: records subcommand, fails loudly on eval/build when KS_FORBID_NIX_BUILD=1
        nix_shim = self.bin_dir / "nix"
        nix_shim.write_text(
            f"#!{bash_bin}\n"
            "set -euo pipefail\n"
            f'echo "$*" >> "{self.log_dir}/nix.log"\n'
            'sub="${1:-}"\n'
            'if [ "$sub" = "eval" ] || [ "$sub" = "build" ]; then\n'
            '  if [ "${KS_FORBID_NIX_BUILD:-0}" = "1" ]; then\n'
            '    echo "FORBIDDEN: nix $sub invoked during zero-eval signed-cache hit!" >&2\n'
            "    exit 99\n"
            "  fi\n"
            f'  printf "%s\\n" "{self.act_v2}"\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$sub" = "copy" ]; then\n'
            '  if [[ " $* " != *" --option require-sigs true "* ]]; then\n'
            '    echo "nix copy missing --option require-sigs true" >&2\n'
            "    exit 98\n"
            "  fi\n"
            f'  echo "$*" >> "{self.log_dir}/nix-copy.log"\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        nix_shim.chmod(0o755)

    def _write_config(
        self,
        *,
        use_root_ca: bool = True,
        use_pubkey: bool = False,
        allowed_subjects: list[str] | None = None,
        allowed_san_uris: list[str] | None = None,
        max_age_seconds: int = 0,
    ) -> None:
        trust_dir = self.cfg_dir / "trust"
        shutil.rmtree(trust_dir, ignore_errors=True)
        (trust_dir / "pubkeys").mkdir(parents=True)
        if use_root_ca:
            shutil.copyfile(self.pki["root_cert"], trust_dir / "root-ca.pem")
        if use_pubkey:
            shutil.copyfile(self.pki["cosign_pub"], trust_dir / "pubkeys/key-0.pem")

        defaults = {
            "defaultFlake": "ks-terminal",
            "offline": False,
            "stateVersion": "25.05",
            "backupFileExtension": "hm-backup",
            "system": "x86_64-linux",
            "desktopEnvironment": "hyprland",
            "updateChannel": "stable",
            "evalProduct": "",
            "signedCache": {
                "enable": True,
                "channelUrl": self.server.url,
                "substituter": "https://cache.example.com/nix-cache",
                "hasRootCa": use_root_ca,
                "publicKeyCount": 1 if use_pubkey else 0,
                "allowedLeafSubjects": allowed_subjects or [],
                "allowedLeafSanUris": allowed_san_uris or [],
                "maxAgeSeconds": max_age_seconds,
            },
        }
        (self.cfg_dir / "defaults.json").write_text(json.dumps(defaults), encoding="utf-8")

        users = {
            "alice": {
                "enable": True,
                "flake": f"{self.repo_dir}#alice@workstation",
                "offline": False,
                "stateVersion": "25.05",
                "backupFileExtension": "hm-backup",
                "fullName": "Alice Example",
                "email": "alice@example.com",
                "sshAutoLoad": False,
            }
        }
        (self.cfg_dir / "users.json").write_text(json.dumps(users), encoding="utf-8")

    def _publish_manifest(
        self,
        *,
        rev: str | None = None,
        attr: str = "alice@workstation",
        system: str = "x86_64-linux",
        store_path: str | None = None,
        manifest_overrides: dict[str, object] | None = None,
        sign_key: Path | None = None,
        cert_file: Path | None = None,
        chain_file: Path | None = None,
        include_sig: bool = True,
        tamper_after_sign: bool = False,
        url_rev: str | None = None,
    ) -> Path:
        target_rev = rev or self.rev
        entry_dir = self.channel_dir / system / attr / (url_rev or target_rev)
        if entry_dir.exists():
            shutil.rmtree(entry_dir)
        entry_dir.mkdir(parents=True)

        manifest: dict[str, object] = {
            "schemaVersion": 1,
            "rev": target_rev,
            "attr": attr,
            "system": system,
            "storePath": store_path or self.act_v1,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if manifest_overrides:
            manifest.update(manifest_overrides)

        manifest_path = entry_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")

        if include_sig:
            key = sign_key or self.pki["leaf_key"]
            sig = _sign_b64(key, manifest_path)
            (entry_dir / "manifest.json.sig").write_text(sig, encoding="utf-8")

        if tamper_after_sign:
            manifest_path.write_text(
                manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
            )

        if cert_file is not None:
            shutil.copyfile(cert_file, entry_dir / "manifest.json.cert")
        if chain_file is not None:
            shutil.copyfile(chain_file, entry_dir / "manifest.json.chain")

        return entry_dir

    def _run_apply(
        self,
        *extra_args: str,
        forbid_nix_build: bool = False,
        timeout: float | None = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["KS_HOME_CONFIG_DIR"] = str(self.cfg_dir)
        env["KS_HOME_DIR_OVERRIDE"] = str(self.home_dir)
        env["KS_TEST_CALLER"] = "alice"
        env["KS_FORBID_NIX_BUILD"] = "1" if forbid_nix_build else "0"
        return subprocess.run(
            ["bash", str(KS_HOME_APPLY_SH), *extra_args, "alice"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    def _has_real_activation_pkg(self) -> bool:
        return Path(self.act_v1, "activate").is_file()

    def test_01_valid_x509_chain_zero_eval_hit(self) -> None:
        self._write_config(
            use_root_ca=True,
            allowed_subjects=["CN=home-channel-signer.example.com"],
            allowed_san_uris=["https://git.example.com/org/dotfiles"],
        )
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])

        if self._has_real_activation_pkg():
            res = self._run_apply(forbid_nix_build=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("source=signed-cache", res.stdout)
            stamp = json.loads(
                (self.home_dir / ".local/state/keystone/home-applied.json").read_text()
            )
            self.assertEqual(stamp["source"], "signed-cache")
            self.assertEqual(stamp["rev"], self.rev)
            self.assertEqual(stamp["activationPackage"], self.act_v1)
            self.assertIsInstance(stamp["durationMs"], int)
        else:
            # Outside Nix sandbox, verify verifier directly + nix copy invocation
            res = subprocess.run(
                [
                    sys.executable, str(KS_VERIFY_PY),
                    "--manifest", str(self.channel_dir / "x86_64-linux/alice@workstation" / self.rev / "manifest.json"),
                    "--signature", str(self.channel_dir / "x86_64-linux/alice@workstation" / self.rev / "manifest.json.sig"),
                    "--cert", str(self.channel_dir / "x86_64-linux/alice@workstation" / self.rev / "manifest.json.cert"),
                    "--trust-dir", str(self.cfg_dir / "trust"),
                    "--rev", self.rev,
                    "--attr", "alice@workstation",
                    "--system", "x86_64-linux",
                    "--defaults-json", str(self.cfg_dir / "defaults.json"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["verificationMode"], "root-ca")
            self.assertEqual(out["storePath"], self.act_v1)

    def test_02_valid_cosign_pubkey_zero_eval_hit(self) -> None:
        self._write_config(use_root_ca=False, use_pubkey=True)
        self._publish_manifest(sign_key=self.pki["cosign_key"], cert_file=None)

        if self._has_real_activation_pkg():
            res = self._run_apply(forbid_nix_build=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("source=signed-cache", res.stdout)
        else:
            res = subprocess.run(
                [
                    sys.executable, str(KS_VERIFY_PY),
                    "--manifest", str(self.channel_dir / "x86_64-linux/alice@workstation" / self.rev / "manifest.json"),
                    "--signature", str(self.channel_dir / "x86_64-linux/alice@workstation" / self.rev / "manifest.json.sig"),
                    "--trust-dir", str(self.cfg_dir / "trust"),
                    "--rev", self.rev,
                    "--attr", "alice@workstation",
                    "--system", "x86_64-linux",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)["verificationMode"], "cosign-pub")

    def test_03_tampered_manifest_fails_closed(self) -> None:
        self._write_config(use_root_ca=True)
        self._publish_manifest(
            cert_file=self.pki["leaf_fullchain"], tamper_after_sign=True
        )
        res = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("detached signature verification failed", res.stderr)

    def test_04_unsigned_missing_sig_fails_closed(self) -> None:
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"], include_sig=False)
        res = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("without signature", res.stderr)

    def test_05_wrong_root_ca_fails_closed(self) -> None:
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["rogue_leaf_cert"])
        res = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("X.509 certificate chain verification failed", res.stderr)

    def test_06_expired_leaf_cert_fails_closed(self) -> None:
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["expired_fullchain"])
        res = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("X.509 certificate chain verification failed", res.stderr)

    def test_07_subject_and_san_constraints_fail_closed(self) -> None:
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])
        self._write_config(
            use_root_ca=True, allowed_subjects=["CN=wrong-signer.example.com"]
        )
        res_subj = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_subj.returncode, 1, res_subj.stderr)
        self.assertIn("allowedLeafSubjects", res_subj.stderr)

        self._write_config(
            use_root_ca=True,
            allowed_san_uris=["https://git.example.com/other/repo"],
        )
        res_san = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_san.returncode, 1, res_san.stderr)
        self.assertIn("allowedLeafSanUris", res_san.stderr)

    def test_08_mismatched_fields_and_traversal_fail_closed(self) -> None:
        self._write_config(use_root_ca=True)
        bad_cases: list[dict[str, object]] = [
            {"schemaVersion": 2},
            {"rev": "a" * 40},
            {"attr": "bob@workstation"},
            {"system": "aarch64-linux"},
            {"storePath": "/etc/passwd"},
            {"storePath": "/nix/store/../../etc/passwd"},
            {"outputs": {"sidecar": "/tmp/not-in-store"}},
        ]
        for overrides in bad_cases:
            with self.subTest(overrides=overrides):
                self._publish_manifest(
                    cert_file=self.pki["leaf_fullchain"],
                    manifest_overrides=overrides,
                )
                res = self._run_apply(forbid_nix_build=True)
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertIn("ks-home-verify-manifest:", res.stderr)

        # Also test maxAgeSeconds expiration
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self._write_config(use_root_ca=True, max_age_seconds=60)
        self._publish_manifest(
            cert_file=self.pki["leaf_fullchain"],
            manifest_overrides={"timestamp": old_ts},
        )
        res_old = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_old.returncode, 1, res_old.stderr)
        self.assertIn("manifest expired", res_old.stderr)

    def test_09_cache_miss_404_falls_back_to_local_build(self) -> None:
        if not self._has_real_activation_pkg():
            self.skipTest("requires real activation package")
        self._write_config(use_root_ca=True)
        res = self._run_apply(forbid_nix_build=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("signed cache miss", res.stderr)
        self.assertIn("source=local-eval", res.stdout)

    def test_10_dirty_checkout_skips_cache_and_falls_back(self) -> None:
        if not self._has_real_activation_pkg():
            self.skipTest("requires real activation package")
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])
        (self.repo_dir / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        res = self._run_apply(forbid_nix_build=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("is dirty; skipping signed cache", res.stderr)
        self.assertIn("source=local-eval", res.stdout)

    def test_11_local_build_and_dev_bypass_signed_cache(self) -> None:
        if not self._has_real_activation_pkg():
            self.skipTest("requires real activation package")
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])
        for flag in ("--local-build", "--dev"):
            with self.subTest(flag=flag):
                res = self._run_apply(flag, forbid_nix_build=False)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("source=local-eval", res.stdout)

    def test_12_parallel_build_does_not_block_on_lock(self) -> None:
        if not self._has_real_activation_pkg():
            self.skipTest("requires real activation package")
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])
        lock_file = self.home_dir / ".local/state/keystone/home-apply.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("w") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            start = time.monotonic()
            res = self._run_apply("--build", forbid_nix_build=True, timeout=5.0)
            elapsed = time.monotonic() - start
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), self.act_v1)
            self.assertLess(elapsed, 5.0)

    def test_13_x509_codesign_eku_and_dn_san_spoofing_rejected(self) -> None:
        self._write_config(
            use_root_ca=True,
            allowed_subjects=["CN=home-channel-signer.example.com"],
            allowed_san_uris=["https://git.example.com/org/dotfiles"],
        )
        # serverAuth-only TLS leaf must be rejected by -purpose codesign -x509_strict
        self._publish_manifest(cert_file=self.pki["tls_fullchain"])
        res_tls = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_tls.returncode, 1, res_tls.stderr)
        self.assertIn("X.509 certificate chain verification failed", res_tls.stderr)

        # Crafted O=Evil,CN=... + comma-in-SAN-URI must be rejected
        self._publish_manifest(cert_file=self.pki["spoof_fullchain"])
        res_spoof = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_spoof.returncode, 1, res_spoof.stderr)
        self.assertIn("not in allowedLeafSubjects", res_spoof.stderr)

        # Even without subject check, comma-in-SAN-URI must be rejected by DER parser
        self._write_config(
            use_root_ca=True,
            allowed_san_uris=["https://git.example.com/org/dotfiles"],
        )
        res_san = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_san.returncode, 1, res_san.stderr)
        self.assertIn("allowedLeafSanUris", res_san.stderr)

    def test_14_separate_chain_ed25519_and_future_timestamp(self) -> None:
        # Separate manifest.json.cert + manifest.json.chain
        self._write_config(use_root_ca=True)
        self._publish_manifest(
            cert_file=self.pki["leaf_cert"], chain_file=self.pki["inter_cert"]
        )
        if self._has_real_activation_pkg():
            res = self._run_apply("--build", forbid_nix_build=True)
            self.assertEqual(res.returncode, 0, res.stderr)

        # Future timestamp rejected even when maxAgeSeconds == 0
        future_ts = (datetime.now(timezone.utc) + timedelta(days=30)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self._publish_manifest(
            cert_file=self.pki["leaf_fullchain"],
            manifest_overrides={"timestamp": future_ts},
        )
        res_future = self._run_apply(forbid_nix_build=True)
        self.assertEqual(res_future.returncode, 1, res_future.stderr)
        self.assertIn("too far in the future", res_future.stderr)

        # Ed25519 cosign-pub verification
        self._write_config(use_root_ca=False, use_pubkey=False)
        shutil.copyfile(
            self.pki["ed25519_pub"], self.cfg_dir / "trust/pubkeys/key-0.pem"
        )
        entry_dir = self._publish_manifest(include_sig=False, cert_file=None)
        manifest_path = entry_dir / "manifest.json"
        sig_bin = self.tmp / "ed25519.sig.bin"
        _run(
            [
                "openssl", "pkeyutl", "-sign", "-inkey", str(self.pki["ed25519_key"]),
                "-rawin", "-in", str(manifest_path), "-out", str(sig_bin),
            ]
        )
        (entry_dir / "manifest.json.sig").write_text(
            base64.b64encode(sig_bin.read_bytes()).decode("ascii") + "\n",
            encoding="utf-8",
        )
        if self._has_real_activation_pkg():
            res_ed = self._run_apply("--build", forbid_nix_build=True)
            self.assertEqual(res_ed.returncode, 0, res_ed.stderr)

    def test_15_nix_copy_invoked_for_missing_paths_and_pinned_local_rev(self) -> None:
        self._write_config(use_root_ca=True)
        # Publish manifest with missing sidecar output -> nix copy MUST be called with require-sigs true
        self._publish_manifest(
            cert_file=self.pki["leaf_fullchain"],
            manifest_overrides={"outputs": {"runtime": FAKE_SIDECAR_PATH}},
        )
        if self._has_real_activation_pkg():
            res = self._run_apply("--build", forbid_nix_build=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            copy_log = (self.log_dir / "nix-copy.log").read_text(encoding="utf-8")
            self.assertIn("--option require-sigs true", copy_log)
            self.assertIn(FAKE_SIDECAR_PATH, copy_log)

        # Pinned git+file://?rev=<old_rev> must honor <old_rev>, NOT current HEAD
        old_rev = self.rev
        (self.repo_dir / "second.txt").write_text("v2\n", encoding="utf-8")
        _run(["git", "add", "second.txt"], cwd=self.repo_dir)
        _run(["git", "commit", "-q", "-m", "second"], cwd=self.repo_dir)
        self.assertNotEqual(
            _run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir).stdout.strip(),
            old_rev,
        )
        if self._has_real_activation_pkg():
            res_pin = self._run_apply(
                "--build",
                "--flake",
                f"git+file://{self.repo_dir}?rev={old_rev}#alice@workstation",
                forbid_nix_build=True,
            )
            self.assertEqual(res_pin.returncode, 0, res_pin.stderr)
            self.assertEqual(res_pin.stdout.strip(), self.act_v1)

    def test_16_rev_source_semantics_and_mixed_anchor_policy(self) -> None:
        self._write_config(use_root_ca=True)
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])

        # path: with ?rev= must fall back to local build (never hit signed cache)
        res_path = self._run_apply(
            "--build",
            "--flake",
            f"path:{self.repo_dir}?rev={self.rev}#alice@workstation",
            forbid_nix_build=True,
        )
        self.assertNotEqual(res_path.returncode, 0)
        self.assertIn("falling back to local build", res_path.stderr)

        # Plain local path with ?rev= must fall back to local build
        res_plain = self._run_apply(
            "--build",
            "--flake",
            f"{self.repo_dir}?rev={self.rev}#alice@workstation",
            forbid_nix_build=True,
        )
        self.assertNotEqual(res_plain.returncode, 0)
        self.assertIn("falling back to local build", res_plain.stderr)

        # Dirty git+file:// checkout with ?rev= must fall back to local build
        (self.repo_dir / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        res_dirty = self._run_apply(
            "--build",
            "--flake",
            f"git+file://{self.repo_dir}?rev={self.rev}#alice@workstation",
            forbid_nix_build=True,
        )
        self.assertNotEqual(res_dirty.returncode, 0)
        self.assertIn("falling back to local build", res_dirty.stderr)
        (self.repo_dir / "untracked.txt").unlink()

        # Subdirectory flake inside a clean Git repo at the same commit MUST
        # fall back to local build instead of reusing the repo root's channel entry
        sub_dir = self.repo_dir / "subflake"
        sub_dir.mkdir()
        (sub_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
        _run(["git", "add", "subflake/flake.nix"], cwd=self.repo_dir)
        _run(["git", "commit", "-q", "-m", "add subflake"], cwd=self.repo_dir)
        sub_rev = _run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir).stdout.strip()
        self.rev = sub_rev
        self._publish_manifest(cert_file=self.pki["leaf_fullchain"])
        res_sub = self._run_apply(
            "--build",
            "--flake",
            f"{sub_dir}#alice@workstation",
            forbid_nix_build=True,
        )
        self.assertNotEqual(res_sub.returncode, 0)
        self.assertIn("repository subdirectory", res_sub.stderr)

        # Mixed-anchor (root CA + pinned pubkey) with allowedLeafSubjects configured
        # MUST fail closed when manifest.json.cert is omitted
        self._write_config(
            use_root_ca=True,
            use_pubkey=True,
            allowed_subjects=["ks-home-ci-signer"],
        )
        self._publish_manifest(cert_file=None)
        res_mixed = self._run_apply("--build", forbid_nix_build=True)
        self.assertEqual(res_mixed.returncode, 1, res_mixed.stderr)
        self.assertIn("leaf certificate is required", res_mixed.stderr)


if __name__ == "__main__":
    unittest.main()
