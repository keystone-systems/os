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


STORE_PATH = "/nix/store/00000000000000000000000000000000-nixos-system-host-a"


class KsPublishTests(unittest.TestCase):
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
            os_attr = "nixosConfigurations.host-a.config.system.build.toplevel"
            for flags, reason, result in [
                (["--dry-run-dir", str(flake / "dry")], "dry run", "wrote locally"),
                (["--skip-nix-copy"], "--skip-nix-copy", "published"),
                ([], None, "published"),
                (["--verbose"], None, "published"),
                (["--prebuilt-closure", f"{os_attr}={STORE_PATH}-26.11"], None, "published"),
            ]:
                with (
                    self.subTest(flags=flags),
                    redirect_stderr(io.StringIO()) as logs,
                    patch.object(publish.os, "umask"),
                    patch.object(publish, "_git_head_rev", return_value="a" * 40),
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
                    commands = [call.args[0] for call in run.call_args_list]
                    if "--prebuilt-closure" in flags:
                        self.assertEqual(commands[0], ["nix", "path-info", "--recursive", STORE_PATH + "-26.11"])
                        self.assertFalse(any(command[-1].endswith(f"#{os_attr}") for command in commands))
                        self.assertEqual(publish.sign_and_publish_manifest.call_args_list[0].kwargs["store_path"], STORE_PATH + "-26.11")
                    else:
                        self.assertIn("build 1/3 OS host-a", output)
                    self.assertTrue(all(command[0] == "nix" for command in commands))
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

    def _write_publish_fixture(self, flake: Path) -> None:
        (flake / "fleet-root-ca.pem").touch()
        (flake / "fleet-trust.json").write_text(json.dumps({
            "cache": "https://cache.example.com/fleet",
            "trustedPublicKeys": ["test:key"],
            "modes": {"host-a": "signed", "host-a-backup": "signed"},
            "publish": {
                "openbaoUrl": "https://bao.example.com",
                "osChannelSubject": "os-channel.example.com",
            },
        }))

    def test_openbao_signing_login_follows_nix_copy_and_verification(self) -> None:
        creds = {
            "AWS_ACCESS_KEY_ID": "test-access",
            "AWS_SECRET_ACCESS_KEY": "test-secret",
            "NIX_CACHE_SIGNING_KEY": "test:key",
        }
        for cache_creds, failed_command in (
            ("env", None), ("openbao", None), ("env", "copy"), ("openbao", "store"),
        ):
            with (
                self.subTest(cache_creds=cache_creds, failed_command=failed_command),
                tempfile.TemporaryDirectory() as td,
                patch.dict(os.environ, creds if cache_creds == "env" else {}, clear=True),
                patch.object(publish.os, "umask"),
                patch.object(publish, "_git_head_rev", return_value="a" * 40),
                patch.object(publish, "_build_flake_attr", return_value=STORE_PATH),
                patch.object(publish, "acquire_openbao_token") as login,
                patch.object(publish, "_revoke_openbao_token") as revoke,
                patch.object(publish, "load_cache_creds_from_openbao") as load_creds,
                patch.object(publish, "issue_openbao_leaf") as issue,
                patch.object(publish, "sign_and_publish_manifest") as sign,
                patch.object(publish.subprocess, "run") as run,
                redirect_stderr(io.StringIO()),
            ):
                flake = Path(td)
                self._write_publish_fixture(flake)
                events = []
                tokens = iter(["cache-token", "signing-token"] if cache_creds == "openbao" else ["signing-token"])

                def acquire(*args, **kwargs):
                    token = next(tokens)
                    events.append(("login", token))
                    return token, True

                def nix(command, **kwargs):
                    events.append(("nix", command[1]))
                    if command[1] == failed_command:
                        raise subprocess.CalledProcessError(1, command)
                    return subprocess.CompletedProcess(command, 0)

                def issue_leaf(url, token, **kwargs):
                    events.append(("issue", token))
                    return (flake / "unused",) * 3

                login.side_effect = acquire
                revoke.side_effect = lambda url, token: events.append(("revoke", token))
                load_creds.side_effect = lambda url, token, *args, **kwargs: events.append(("kv", token)) or creds
                sign.side_effect = lambda **kwargs: events.append(("sign", "manifest"))
                run.side_effect = nix
                issue.side_effect = issue_leaf
                flags = ["--ci", "--host", "host-a"]
                if failed_command:
                    with self.assertRaises(subprocess.CalledProcessError):
                        publish.cmd_publish(flags, lambda: flake)
                else:
                    self.assertEqual(publish.cmd_publish(flags, lambda: flake), 0)

                expected = []
                if cache_creds == "openbao":
                    expected.extend([("login", "cache-token"), ("kv", "cache-token"), ("revoke", "cache-token")])
                expected.append(("nix", "copy"))
                if failed_command != "copy":
                    expected.append(("nix", "store"))
                if not failed_command:
                    expected.extend([
                        ("login", "signing-token"), ("issue", "signing-token"),
                        ("sign", "manifest"), ("revoke", "signing-token"),
                    ])
                self.assertEqual(events, expected)

    def test_prebuilt_os_closure_rejects_swapped_host_with_shared_prefix(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(publish, "_git_head_rev", return_value="a" * 40),
            patch.object(publish.subprocess, "run") as run,
            redirect_stderr(io.StringIO()) as logs,
        ):
            flake = Path(td)
            self._write_publish_fixture(flake)
            attr = "nixosConfigurations.host-a.config.system.build.toplevel"
            with self.assertRaises(SystemExit) as error:
                publish.cmd_publish(
                    ["--host", "host-a", "--prebuilt-closure", f"{attr}={STORE_PATH}-backup-26.11"],
                    lambda: flake,
                )
            self.assertEqual(error.exception.code, 2)
            self.assertIn("for 'host-a' has a mismatched NixOS system name", logs.getvalue())
            run.assert_not_called()

    def test_explicit_rev_requires_clean_checkout_and_matching_head(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(publish, "_build_flake_attr") as build,
            redirect_stderr(io.StringIO()) as logs,
        ):
            flake = Path(td)
            self._write_publish_fixture(flake)
            git = ["git", "-C", td]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([
                *git, "-c", "user.name=Publish Test", "-c", "user.email=test@example.com",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Test fixture",
            ], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            with self.assertRaises(SystemExit):
                publish.cmd_publish(["--rev", "0" * 40], lambda: flake)
            self.assertIn("--rev must match git HEAD", logs.getvalue())

            (flake / "untracked").touch()
            with self.assertRaises(SystemExit):
                publish.cmd_publish(["--rev", head], lambda: flake)
            self.assertIn("working tree is dirty", logs.getvalue())
            build.assert_not_called()

    def test_s3_and_readback_errors_report_sanitized_stderr(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            patch.dict(os.environ, {"NIX_CACHE_SIGNING_KEY": "inherited-key", "AWS_SESSION_TOKEN": "session-value"}),
            patch.object(publish.subprocess, "run") as run,
            redirect_stderr(io.StringIO()) as logs,
        ):
            creds = {"NIX_CACHE_SIGNING_KEY": "kv-key", "AWS_SECRET_ACCESS_KEY": "aws-value"}
            get, put = publish._s3_publication_io("https://cache.example.com/fleet", "channel", creds, Path(td))
            for operation, request in (
                ("S3 get-object manifest.json", lambda: get("manifest.json")),
                ("S3 put-object manifest.json", lambda: put("manifest.json", b"{}", "application/json", immutable=True)),
                ("HTTPS readback manifest.json", lambda: publish._read_back_publication(
                    "https://cache.example.com/fleet", "channel",
                )),
            ):
                with self.subTest(operation=operation):
                    logs.seek(0)
                    logs.truncate()
                    secrets_in_stderr = b"session-value"
                    if operation.startswith("S3"):
                        secrets_in_stderr += b" aws-value kv-key"
                    run.return_value = subprocess.CompletedProcess(
                        [], 1, stderr=b"request denied\x1b " + secrets_in_stderr,
                    )
                    with self.assertRaises(SystemExit):
                        request()
                    self.assertIn(f"{operation} failed (exit 1): request denied", logs.getvalue())
                    self.assertIn("[redacted]", logs.getvalue())
                    for secret in secrets_in_stderr.decode().split():
                        self.assertNotIn(secret, logs.getvalue())
                    self.assertNotIn("\x1b", logs.getvalue())
                    if operation.startswith("S3"):
                        aws_env = run.call_args.kwargs["env"]
                        self.assertNotIn("NIX_CACHE_SIGNING_KEY", aws_env)
                        self.assertEqual(aws_env["AWS_SECRET_ACCESS_KEY"], "aws-value")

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

    def test_s3_interruption_replays_reserved_bytes_and_commits_last(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, key, cert, chain = _make_root_and_leaf(Path(td), "os-channel.example.com")
            objects = {}
            writes = []
            fail_chain = True
            real_run = subprocess.run

            def aws_run(command, **kwargs):
                if command[0] == "openssl":
                    return real_run(command, **kwargs)
                self.assertEqual(command[:4], [
                    "aws", "--endpoint-url", "https://cache.example.com", "s3api",
                ])
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(command[command.index("--bucket") + 1], "fleet")
                object_key = command[command.index("--key") + 1]
                self.assertTrue(object_key.startswith("prefix/os-channels/"))
                name = object_key.rsplit("/", 1)[-1]
                operation = command[4]
                if operation == "get-object":
                    if name not in objects:
                        return subprocess.CompletedProcess(command, 1, stderr=b"(NoSuchKey) when calling the GetObject operation")
                    Path(command[-1]).write_bytes(objects[name])
                else:
                    self.assertEqual(operation, "put-object")
                    writes.append(name)
                    if name in ("publication.json", "manifest.json"):
                        self.assertEqual(command[-2:], ["--if-none-match", "*"])
                        if name in objects:
                            return subprocess.CompletedProcess(command, 1, stderr=b"(PreconditionFailed) when calling the PutObject operation")
                    if name == "manifest.json.chain" and fail_chain:
                        return subprocess.CompletedProcess(command, 1, stderr=b"upload interrupted")
                    if name == "manifest.json":
                        self.assertTrue(all(f"manifest.json.{suffix}" in objects for suffix in ("sig", "cert", "chain")))
                    objects[name] = Path(command[command.index("--body") + 1]).read_bytes()
                return subprocess.CompletedProcess(command, 0, stderr=b"")

            args = dict(
                kind="os", system="x86_64-linux", attr="host-a", rev="a" * 40,
                key_path=key, crt_path=cert, chain_path=chain, root_ca_file=root,
                expected_subject="os-channel.example.com", cache_url="https://cache.example.com/fleet/prefix",
            )
            with patch.object(publish.subprocess, "run", side_effect=aws_run):
                with self.assertRaises(SystemExit):
                    publish.sign_and_publish_manifest(store_path=STORE_PATH, **args)
                self.assertNotIn("manifest.json", objects)
                reservation = json.loads(objects["publication.json"])
                fail_chain = False
                writes.clear()
                self.assertTrue(publish.sign_and_publish_manifest(store_path=STORE_PATH, **args).endswith("/manifest.json"))
                self.assertEqual(writes, [
                    "publication.json", "manifest.json.sig", "manifest.json.cert",
                    "manifest.json.chain", "manifest.json",
                ])
                self.assertEqual(objects["manifest.json.sig"].decode(), reservation["signature"])
                writes.clear()
                publish.sign_and_publish_manifest(store_path=STORE_PATH, **args)
                with self.assertRaises(SystemExit):
                    publish.sign_and_publish_manifest(store_path=STORE_PATH + "-different", **args)
                self.assertEqual(writes, [])

    def test_https_readback_checks_signed_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            root, key, cert, chain = _make_root_and_leaf(work, "os-channel.example.com")
            args = dict(
                kind="os", system="x86_64-linux", attr="host-a", rev="a" * 40,
                store_path=STORE_PATH, key_path=key, crt_path=cert, chain_path=chain,
                root_ca_file=root, expected_subject="os-channel.example.com",
                cache_url="https://cache.example.com/fleet",
            )
            manifest = publish.sign_and_publish_manifest(dry_run_dir=work / "dry", **args)
            real_run = subprocess.run
            readbacks = []
            tamper = False

            def run(command, **kwargs):
                if command[0] == "openssl":
                    return real_run(command, **kwargs)
                self.assertEqual(command[0], "curl")
                self.assertEqual(command[command.index("--proto") + 1], "=https")
                self.assertTrue(command[-1].startswith("https://readback.example.com/os-channels/"))
                name = command[-1].rsplit("/", 1)[-1]
                readbacks.append(name)
                data = (manifest.parent / name).read_bytes()
                if tamper and name == "manifest.json":
                    data = data.replace(STORE_PATH.encode(), b"/nix/store/wrong")
                return subprocess.CompletedProcess(command, 0, stdout=data)

            def get(name):
                return (manifest.parent / name).read_bytes()

            with (
                patch.object(publish, "_s3_publication_io", return_value=(get, None)),
                patch.object(publish.subprocess, "run", side_effect=run),
            ):
                publish.sign_and_publish_manifest(verify_url="https://readback.example.com", **args)
                self.assertEqual(readbacks, [
                    "manifest.json", "manifest.json.sig", "manifest.json.cert", "manifest.json.chain",
                ])
                tamper = True
                with self.assertRaises(SystemExit):
                    publish.sign_and_publish_manifest(verify_url="https://readback.example.com", **args)

    def test_legacy_sops_commands_frozen_by_default(self) -> None:
        env_backup = os.environ.pop("KS_LEGACY_SOPS", None)
        try:
            with patch.object(secrets.subprocess, "run") as run:
                for sub in ("edit", "sync", "rekey"):
                    with self.assertRaises(SystemExit) as ctx:
                        secrets.cmd_secrets([sub], lambda: Path("/nonexistent"))
                    self.assertEqual(ctx.exception.code, 1)
                run.assert_not_called()
        finally:
            if env_backup is not None:
                os.environ["KS_LEGACY_SOPS"] = env_backup


if __name__ == "__main__":
    unittest.main()
