"""Unit tests for `ks publish` (zero-SOPS OpenBao publisher) and frozen legacy SOPS gate."""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

    def test_publish_progress_counts_builds_and_distinguishes_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flake = Path(td)
            (flake / "fleet-root-ca.pem").touch()
            (flake / "fleet-trust.json").write_text(json.dumps({
                "cache": "https://cache.example.com/fleet",
                "trustedPublicKeys": ["test:key"],
                "modes": {"host-a": "signed"},
                "publish": {
                    "openbaoUrl": "https://bao.example.com",
                    "osChannelSubject": "os-channel.example.com",
                    "homeTargets": ["user@host-a"],
                },
            }))
            key = flake / "test.key"
            for flags, reason, result in [
                (["--dry-run-dir", str(flake / "dry")], "dry run", "wrote locally"),
                (["--skip-nix-copy"], "--skip-nix-copy", "published"),
                ([], None, "published"),
                (["--verbose"], None, "published"),
            ]:
                with (
                    self.subTest(flags=flags),
                    redirect_stderr(io.StringIO()) as logs,
                    patch.object(publish.os, "umask"),
                    patch.object(publish, "acquire_openbao_token", return_value=("test", False)),
                    patch.object(publish, "load_cache_creds_from_openbao", return_value={}),
                    patch.object(publish, "issue_openbao_leaf", return_value=(key, key, key)),
                    patch.object(publish, "sign_and_publish_manifest", return_value="manifest.json"),
                    patch.object(publish, "_publish_nix_closures") as copy,
                    patch.object(publish.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout="/nix/store/test\n",
                    )) as run,
                ):
                    self.assertEqual(publish.cmd_publish(
                        ["--ci", "--rev", "a" * 40, "--extra-attr", ".#packages.test", *flags],
                        lambda: flake,
                    ), 0)
                    output = logs.getvalue()
                    self.assertIn("build 1/3 OS host-a", output)
                    self.assertIn("build 2/3 Home user@host-a", output)
                    self.assertIn("build 3/3 extra .#packages.test", output)
                    self.assertTrue(run.call_args.args[0][-1].endswith("#packages.test"))
                    self.assertIn("manifest 2/2 Home user@host-a", output)
                    self.assertIn(f"verified and {result} 2 manifests", output)
                    self.assertEqual("manifest.json" in output, "--verbose" in flags)
                    self.assertIn("aaaaaaaa", output)
                    self.assertNotIn("aaaaaaaaa", output)
                    self.assertNotIn("\r", output)
                    self.assertNotIn("\x1b", output)
                    if reason:
                        copy.assert_not_called()
                        self.assertIn(f"skipping Nix cache upload and verification ({reason})", output)
                    else:
                        copy.assert_called_once()

    def test_interactive_success_clears_each_target_without_scrollback(self) -> None:
        with (
            redirect_stderr(io.StringIO()) as logs,
            patch.object(logs, "isatty", return_value=True),
            patch.dict(os.environ, {"CI": "", "TERM": "xterm"}),
        ):
            for label in ("build 1/1 OS host-a", "manifest 1/1 OS host-a"):
                with publish._progress(label, ci=False):
                    pass
            self.assertNotIn("\n", logs.getvalue())
            self.assertTrue(logs.getvalue().endswith("\r\x1b[2K"))

    def test_interactive_build_progress_refreshes_and_ends_before_failure(self) -> None:
        with (
            redirect_stderr(io.StringIO()) as logs,
            patch.object(logs, "isatty", return_value=True),
            patch.dict(os.environ, {"CI": "", "TERM": "xterm"}),
            patch.object(publish.shutil, "get_terminal_size", return_value=os.terminal_size((80, 24))),
            patch.object(publish, "time") as clock,
            patch.object(publish, "threading") as ticker,
            patch.object(publish.subprocess, "run", side_effect=subprocess.CalledProcessError(
                1, ["nix", "build"], stderr="test build error",
            )),
        ):
            clock.monotonic.side_effect = [10, 10, 11, 72]
            event = ticker.Event.return_value
            event.wait.side_effect = [False, True]
            ticker.Thread.return_value.start.side_effect = lambda: ticker.Thread.call_args.kwargs["target"]()
            with self.assertRaises(SystemExit):
                publish._build_flake_attr(Path("."), "packages.test", label="build 1/1 extra test", ci=False)
            output = logs.getvalue()
            self.assertIn("\r\x1b[2Kks publish: build 1/1 extra test [0m 01s]", output)
            self.assertIn("[1m 02s]\nks publish: nix build packages.test failed:\ntest build error", output)
            event.set.assert_called_once()
            ticker.Thread.return_value.join.assert_called_once()

    def test_manifest_upload_suppresses_success_output_and_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cert = Path(td) / "leaf.pem"
            cert.touch()
            uploads = []

            def run(command, **kwargs):
                if command[0] == "openssl":
                    Path(command[command.index("-out") + 1]).write_bytes(b"test signature")
                else:
                    self.assertIn("--only-show-errors", command)
                    self.assertNotIn("stderr", kwargs)
                    self.assertTrue(kwargs["check"])
                    uploads.append(command)
                    if len(uploads) == 4:
                        raise subprocess.CalledProcessError(1, command)

            with (
                patch.object(publish.subprocess, "run", side_effect=run),
                patch.object(signed_cache, "_verify_x509_chain") as verify,
                self.assertRaises(subprocess.CalledProcessError),
            ):
                publish.sign_and_publish_manifest(
                    kind="os", system="x86_64-linux", attr="host-a", rev="a" * 40,
                    store_path="/nix/store/test", key_path=cert, crt_path=cert,
                    chain_path=cert, root_ca_file=cert, expected_subject="os-channel.example.com",
                    cache_url="https://cache.example.com/fleet",
                )
            verify.assert_called_once()
            self.assertEqual(len(uploads), 4)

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
