#!/usr/bin/env python3
"""Unit tests for zero-eval signed OS cache channel (`ks_cli.signed_cache` & `update`)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from signed_cache_fixtures import _ChannelServer, _gen_ec_key, _run, _sign_b64, make_root

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages/ks"))

from ks_cli import signed_cache, update  # noqa: E402

FAKE_TOPLEVEL = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-ocean"


class OsSignedCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ks-os-signed-cache-"))
        self.channel_dir = self.tmp / "channel"
        self.channel_dir.mkdir()
        self.server = _ChannelServer(self.channel_dir)
        self.server.__enter__()

        self.trust_dir = self.tmp / "trust"
        (self.trust_dir / "pubkeys").mkdir(parents=True)
        self.cfg_path = self.tmp / "signed-cache.json"

        # Ephemeral PKI: Root CA -> Leaf (codeSigning) + TLS Leaf (serverAuth) + Ed25519
        pki = self.tmp / "pki"
        pki.mkdir()
        self.root_key, self.root_cert = make_root(pki, "Keystone OS Test Root CA")

        self.leaf_key = pki / "leaf.key"
        self.leaf_csr = pki / "leaf.csr"
        self.leaf_cert = pki / "leaf.pem"
        _gen_ec_key(self.leaf_key)
        _run(["openssl", "req", "-new", "-key", str(self.leaf_key), "-subj", "/CN=os-channel-signer.example.com", "-out", str(self.leaf_csr)])
        leaf_ext = pki / "leaf.ext"
        leaf_ext.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=codeSigning\nsubjectAltName=URI:https://git.example.com/org/ks-config\n",
            encoding="utf-8",
        )
        _run(["openssl", "x509", "-req", "-in", str(self.leaf_csr), "-CA", str(self.root_cert), "-CAkey", str(self.root_key), "-CAcreateserial", "-sha256", "-days", "7", "-extfile", str(leaf_ext), "-out", str(self.leaf_cert)])

        self.tls_cert = pki / "tls.pem"
        tls_ext = pki / "tls.ext"
        tls_ext.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n", encoding="utf-8")
        _run(["openssl", "x509", "-req", "-in", str(self.leaf_csr), "-CA", str(self.root_cert), "-CAkey", str(self.root_key), "-CAcreateserial", "-sha256", "-days", "7", "-extfile", str(tls_ext), "-out", str(self.tls_cert)])

        self.ed_key = pki / "ed.key"
        self.ed_pub = pki / "ed.pub"
        _run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(self.ed_key)])
        _run(["openssl", "pkey", "-in", str(self.ed_key), "-pubout", "-out", str(self.ed_pub)])

        # Clean consumer git repo
        self.repo = self.tmp / "ks-config"
        self.repo.mkdir()
        _run(["git", "init", "-q"], cwd=self.repo)
        _run(["git", "config", "user.email", "ops@example.com"], cwd=self.repo)
        _run(["git", "config", "user.name", "Ops"], cwd=self.repo)
        (self.repo / "flake.nix").write_text("{}\n", encoding="utf-8")
        _run(["git", "add", "flake.nix"], cwd=self.repo)
        _run(["git", "commit", "-q", "-m", "init"], cwd=self.repo)
        self.rev = _run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()

    def tearDown(self) -> None:
        self.server.__exit__(None, None, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_cfg(self, *, use_root_ca: bool = True, use_ed_pub: bool = False) -> None:
        shutil.rmtree(self.trust_dir, ignore_errors=True)
        (self.trust_dir / "pubkeys").mkdir(parents=True)
        if use_root_ca:
            shutil.copyfile(self.root_cert, self.trust_dir / "root-ca.pem")
        if use_ed_pub:
            shutil.copyfile(self.ed_pub, self.trust_dir / "pubkeys/key-0.pem")
        self.cfg_path.write_text(
            json.dumps(
                {
                    "enable": True,
                    "system": "x86_64-linux",
                    "channelUrl": self.server.url,
                    "substituter": "https://cache.example.com/nix-cache",
                    "trustDir": str(self.trust_dir),
                    "hasRootCa": use_root_ca,
                    "publicKeyCount": 1 if use_ed_pub else 0,
                    "allowedLeafSubjects": ["CN=os-channel-signer.example.com"] if use_root_ca else [],
                    "allowedLeafSanUris": ["https://git.example.com/org/ks-config"] if use_root_ca else [],
                    "maxAgeSeconds": 0,
                }
            ),
            encoding="utf-8",
        )

    def _publish(
        self,
        *,
        host: str = "ocean",
        cert: Path | None = None,
        tamper: bool = False,
        ed25519: bool = False,
        overrides: dict[str, object] | None = None,
    ) -> None:
        entry = self.channel_dir / "x86_64-linux" / host / self.rev
        shutil.rmtree(entry, ignore_errors=True)
        entry.mkdir(parents=True)
        manifest: dict[str, object] = {
            "schemaVersion": 1,
            "rev": self.rev,
            "attr": host,
            "system": "x86_64-linux",
            "storePath": FAKE_TOPLEVEL,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if overrides:
            manifest.update(overrides)
        mpath = entry / "manifest.json"
        mpath.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        if ed25519:
            sig_bin = self.tmp / "ed.sig"
            _run(["openssl", "pkeyutl", "-sign", "-inkey", str(self.ed_key), "-rawin", "-in", str(mpath), "-out", str(sig_bin)])
            (entry / "manifest.json.sig").write_text(base64.b64encode(sig_bin.read_bytes()).decode("ascii") + "\n", encoding="utf-8")
        else:
            (entry / "manifest.json.sig").write_text(_sign_b64(self.leaf_key, mpath), encoding="utf-8")
        if tamper:
            mpath.write_text(mpath.read_text(encoding="utf-8") + " ", encoding="utf-8")
        if cert is not None:
            shutil.copyfile(cert, entry / "manifest.json.cert")

    def test_valid_x509_hit_invokes_nix_copy_with_require_sigs(self) -> None:
        self._write_cfg(use_root_ca=True)
        self._publish(cert=self.leaf_cert)
        real_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "nix" and cmd[1] == "copy":
                self.assertIn("--option", cmd)
                self.assertIn("require-sigs", cmd)
                self.assertIn("true", cmd)
                self.assertIn(FAKE_TOPLEVEL, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)
        with patch.object(signed_cache.subprocess, "run", side_effect=fake_run):
            resolved = signed_cache.resolve_os_closure(
                repo_root=self.repo, host="ocean", config_path=self.cfg_path
            )
        self.assertEqual(resolved, FAKE_TOPLEVEL)

    def test_valid_ed25519_cosign_pub_hit(self) -> None:
        self._write_cfg(use_root_ca=False, use_ed_pub=True)
        self._publish(ed25519=True)
        real_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "nix" and cmd[1] == "copy":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)
        with patch.object(signed_cache.subprocess, "run", side_effect=fake_run):
            resolved = signed_cache.resolve_os_closure(
                repo_root=self.repo, host="ocean", config_path=self.cfg_path
            )
        self.assertEqual(resolved, FAKE_TOPLEVEL)

    def test_tampered_and_tls_eku_fail_closed(self) -> None:
        self._write_cfg(use_root_ca=True)
        self._publish(cert=self.leaf_cert, tamper=True)
        with self.assertRaises(signed_cache.SignedCacheVerificationError):
            signed_cache.resolve_os_closure(repo_root=self.repo, host="ocean", config_path=self.cfg_path)

        self._publish(cert=self.tls_cert)
        with self.assertRaises(signed_cache.SignedCacheVerificationError):
            signed_cache.resolve_os_closure(repo_root=self.repo, host="ocean", config_path=self.cfg_path)

        future_ts = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._publish(cert=self.leaf_cert, overrides={"timestamp": future_ts})
        with self.assertRaises(signed_cache.SignedCacheVerificationError):
            signed_cache.resolve_os_closure(repo_root=self.repo, host="ocean", config_path=self.cfg_path)

    def test_404_miss_and_dirty_repo_return_none(self) -> None:
        self._write_cfg(use_root_ca=True)
        self.assertIsNone(
            signed_cache.resolve_os_closure(repo_root=self.repo, host="ocean", config_path=self.cfg_path)
        )
        self._publish(cert=self.leaf_cert)
        (self.repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        self.assertIsNone(
            signed_cache.resolve_os_closure(repo_root=self.repo, host="ocean", config_path=self.cfg_path)
        )

    def test_update_runner_bypasses_local_build_on_signed_hit_and_respects_local_build_flag(self) -> None:
        cfg = update.parse_args(
            ["--build", "ocean"], explicit_flake=str(self.repo), env={}, stdin_isatty=False, system_name="Linux", geteuid=lambda: 1000
        )
        runner = update.UpdateRunner(cfg, local_host="ocean")
        with (
            patch.object(signed_cache, "resolve_os_closure", return_value=FAKE_TOPLEVEL) as res_mock,
            patch.object(update.subprocess, "run") as nix_run,
        ):
            out = runner._build_host("ocean")
            self.assertEqual(out, FAKE_TOPLEVEL)
            res_mock.assert_called_once()
            nix_run.assert_not_called()

        cfg_local = update.parse_args(
            ["--build", "--local-build", "ocean"], explicit_flake=str(self.repo), env={}, stdin_isatty=False, system_name="Linux", geteuid=lambda: 1000
        )
        runner_local = update.UpdateRunner(cfg_local, local_host="ocean")
        with patch.object(signed_cache, "resolve_os_closure") as res_mock:
            self.assertIsNone(runner_local._try_signed_os_cache("ocean"))
            res_mock.assert_not_called()

    def test_mixed_anchor_rejects_certless_manifest_when_leaf_allowlist_set(self) -> None:
        # Both root-ca.pem and pubkeys/0.pem configured + allowedLeafSubjects /
        # allowedLeafSanUris set: omitting manifest.json.cert MUST fail closed
        # instead of falling back to pinned pubkeys and bypassing leaf identity checks.
        self._write_cfg(use_root_ca=True, use_ed_pub=True)
        self._publish(cert=None, ed25519=True)
        with self.assertRaisesRegex(
            signed_cache.SignedCacheVerificationError,
            "manifest.json.cert is required",
        ):
            signed_cache.resolve_os_closure(
                repo_root=self.repo, host="ocean", config_path=self.cfg_path
            )

        # Even with only allowedLeafSanUris set, certless manifest MUST fail closed
        cfg_data = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_data["allowedLeafSubjects"] = []
        self.cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        with self.assertRaisesRegex(
            signed_cache.SignedCacheVerificationError,
            "manifest.json.cert is required",
        ):
            signed_cache.resolve_os_closure(
                repo_root=self.repo, host="ocean", config_path=self.cfg_path
            )

        # With the matching leaf cert present, mixed-anchor succeeds
        self._write_cfg(use_root_ca=True, use_ed_pub=True)
        self._publish(cert=self.leaf_cert)
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "nix" and cmd[1] == "copy":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        with patch.object(signed_cache.subprocess, "run", side_effect=fake_run):
            out = signed_cache.resolve_os_closure(
                repo_root=self.repo, host="ocean", config_path=self.cfg_path
            )
            self.assertEqual(out, FAKE_TOPLEVEL)

    def _plan_runner(self):
        cfg = update.parse_args(
            ["--signed-plan", "ocean"], explicit_flake=str(self.repo),
            env={}, stdin_isatty=False, system_name="Linux", geteuid=lambda: 1000,
        )
        runner = update.UpdateRunner(cfg, local_host="controller")
        self.addCleanup(runner.cleanup)
        runner.hosts = ["ocean"]
        runner.modes["ocean"] = "switch"
        runner.plans["ocean"] = update.HostPlan(os_needed=True, os_reason="changed")
        runner.revision = self.rev
        return runner

    def test_signed_plan_reuses_verified_path_for_remote_substitution(self):
        self._write_cfg()
        self._publish(cert=self.leaf_cert)
        runner = self._plan_runner()
        resolve = signed_cache.resolve_os_closure
        real_run = subprocess.run
        imports = []

        def fake_run(cmd, *args, **kwargs):
            if cmd[:2] == ["nix", "copy"]:
                imports.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, *args, **kwargs)

        def exercise(ctx):
            expected = ctx.evaluate_closures(["ocean"])["ocean"]
            self.assertEqual(expected, FAKE_TOPLEVEL)
            nix.assert_not_called()
            built = ctx.build_changed_fleet(["ocean"])
            path = built.get("ocean") or ctx.build_host("ocean")
            self.assertEqual(path, expected)
            ctx.copy_closure("ocean", path, False)
            return 0

        with (
            patch.object(update.operator_plan, "operator_update", side_effect=exercise),
            patch.object(runner, "_ssh_setup", return_value=("operator@ocean", [])),
            patch.object(runner, "_pin_remote_gcroot"),
            patch.object(runner, "_run_nix_checked") as nix,
            patch.object(signed_cache.subprocess, "run", side_effect=fake_run),
            patch.object(signed_cache, "resolve_os_closure",
                         side_effect=lambda **kw: resolve(config_path=self.cfg_path, **kw)) as lookup,
        ):
            self.assertEqual(runner._run_signed_plan(), 0)
        lookup.assert_called_once_with(repo_root=self.repo, host="ocean")
        self.assertEqual(len(imports), 1)
        nix.assert_called_once()
        cmd = nix.call_args.args[0]
        self.assertIn("--substitute-on-destination", cmd)
        self.assertNotIn("--no-check-sigs", cmd)
        self.assertEqual(cmd[-2:], ["ssh-ng://operator@ocean", FAKE_TOPLEVEL])

    def test_mixed_fleet_keeps_evaluated_miss_and_verified_hit(self):
        runner = self._plan_runner()
        hosts = ["ocean", "laptop"]
        drv = "/nix/store/laptop.drv"
        out = "/nix/store/laptop"
        results = json.dumps([{"drvPath": drv, "outputs": {"out": out}}])
        with (
            patch.object(signed_cache, "resolve_os_closure", side_effect=[FAKE_TOPLEVEL, None]),
            patch.object(runner, "_run_nix_checked", side_effect=[drv, "", results]) as nix,
            patch.object(subprocess, "check_output", return_value=out),
        ):
            expected = runner._evaluate_changed_fleet(hosts)
            self.assertEqual(expected, {"ocean": FAKE_TOPLEVEL, "laptop": out})
            self.assertEqual(runner._build_changed_fleet(hosts), expected)
        self.assertIn(drv + "^out", nix.call_args.args[0])
        self.assertNotIn(FAKE_TOPLEVEL, nix.call_args.args[0])

    def test_offline_and_local_copies_do_not_request_remote_substitution(self):
        runner = self._plan_runner()

        def exercise(ctx):
            for offline in (True, False):
                ctx.copy_closure("ocean", FAKE_TOPLEVEL, offline)
                cmd = nix.call_args.args[0]
                self.assertEqual("--offline" in cmd, offline)
                self.assertNotIn("--substitute-on-destination", cmd)
            return 0

        with (
            patch.object(update.operator_plan, "operator_update", side_effect=exercise),
            patch.object(runner, "_ssh_setup", return_value=("operator@ocean", [])),
            patch.object(runner, "_pin_remote_gcroot"),
            patch.object(runner, "_run_nix_checked") as nix,
        ):
            self.assertEqual(runner._run_signed_plan(), 0)

    def test_signed_plan_rejects_invalid_manifest_before_evaluation(self):
        runner = self._plan_runner()
        with (
            patch.object(signed_cache, "resolve_os_closure",
                         side_effect=signed_cache.SignedCacheVerificationError("invalid signature")),
            patch.object(runner, "_run_nix_checked") as nix,
            self.assertRaises(SystemExit),
        ):
            runner._evaluate_changed_fleet(["ocean"])
        nix.assert_not_called()
        self.assertEqual(runner.closures, {})

    def test_wait_for_ci_skips_when_all_needed_hosts_hit_signed_cache(self) -> None:
        cfg = update.parse_args(
            ["--wait-ci", "--build", "host-a"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )
        wait_calls: list[str] = []

        class FakeIntegration(update.DefaultIntegration):
            def wait_for_ci(self, repo_root: Path, revision: str) -> int:
                wait_calls.append(revision)
                return 0

        runner = update.UpdateRunner(cfg, local_host="host-a", integration=FakeIntegration())
        runner.hosts = ["host-a"]
        runner.plans["host-a"] = update.HostPlan(os_needed=True, os_reason="changed")
        with patch.object(signed_cache, "resolve_os_closure", return_value=FAKE_TOPLEVEL) as res_mock:
            runner._wait_for_ci_if_needed()
        res_mock.assert_called_once_with(repo_root=self.repo.resolve(), host="host-a")
        self.assertEqual(wait_calls, [])
        self.assertEqual(runner._signed_os_closures["host-a"], FAKE_TOPLEVEL)

    def test_wait_for_ci_runs_on_cache_miss_and_rechecks_after_ci(self) -> None:
        cfg = update.parse_args(
            ["--wait-ci", "--build", "host-a"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )
        wait_calls: list[str] = []

        class FakeIntegration(update.DefaultIntegration):
            def wait_for_ci(self, repo_root: Path, revision: str) -> int:
                wait_calls.append(revision)
                return 0

        runner = update.UpdateRunner(cfg, local_host="host-a", integration=FakeIntegration())
        runner.hosts = ["host-a"]
        runner.plans["host-a"] = update.HostPlan(os_needed=True, os_reason="changed")
        with patch.object(signed_cache, "resolve_os_closure", side_effect=[None, FAKE_TOPLEVEL]) as res_mock:
            runner._wait_for_ci_if_needed()
            self.assertEqual(wait_calls, [self.rev])
            out = runner._build_host("host-a")
            self.assertEqual(out, FAKE_TOPLEVEL)
        self.assertEqual(res_mock.call_count, 2)
        self.assertEqual(set(runner._signed_os_closures), {"host-a"})
        self.assertEqual(runner._cache_misses, set())

    def test_wait_for_ci_aborts_if_head_changes_during_wait(self) -> None:
        cfg = update.parse_args(
            ["--wait-ci", "--build", "host-a,host-b"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )

        class AdvancingIntegration(update.DefaultIntegration):
            def wait_for_ci(self, repo_root: Path, revision: str) -> int:
                (repo_root / "flake.nix").write_text("{ changed = true; }\n", encoding="utf-8")
                _run(["git", "add", "flake.nix"], cwd=repo_root)
                _run(["git", "commit", "-q", "-m", "advance"], cwd=repo_root)
                return 0

        runner = update.UpdateRunner(cfg, local_host="host-a", integration=AdvancingIntegration())
        runner.hosts = ["host-a", "host-b"]
        runner.plans["host-a"] = update.HostPlan(os_needed=True, os_reason="changed")
        runner.plans["host-b"] = update.HostPlan(os_needed=True, os_reason="changed")
        with (
            patch.object(signed_cache, "resolve_os_closure", side_effect=[FAKE_TOPLEVEL, None]),
            self.assertRaisesRegex(RuntimeError, "checkout revision changed during CI wait"),
        ):
            runner._wait_for_ci_if_needed()

    def test_timing_receipt_written_to_ks_timings_jsonl_and_skipped_on_dry_run(self) -> None:
        timings_file = self.tmp / "state/timings.jsonl"
        cfg = update.parse_args(
            ["--build", "host-a"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )
        runner = update.UpdateRunner(cfg, local_host="host-a")
        runner.hosts = ["host-a"]
        runner.revision = self.rev
        runner._signed_os_closures["host-a"] = FAKE_TOPLEVEL
        with patch.dict(os.environ, {"KS_TIMINGS_JSONL": str(timings_file)}):
            runner._record_timing_receipt(started=0.0, exit_code=0)
        lines = timings_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["schemaVersion"], 1)
        self.assertEqual(rec["rev"], self.rev)
        self.assertEqual(rec["hosts"], ["host-a"])
        self.assertEqual(rec["mode"], "build")
        self.assertEqual(rec["exitCode"], 0)
        self.assertEqual(rec["cacheHits"], ["host-a"])
        for key in ("planMs", "ciWaitMs", "buildMs", "activateMs", "totalMs"):
            self.assertIn(key, rec["phasesMs"])

        dry_cfg = update.parse_args(
            ["--dry-run", "host-a"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )
        dry_runner = update.UpdateRunner(dry_cfg, local_host="host-a")
        dry_runner.hosts = ["host-a"]
        with patch.dict(os.environ, {"KS_TIMINGS_JSONL": str(timings_file)}):
            dry_runner._record_timing_receipt(started=0.0, exit_code=0)
        self.assertEqual(len(timings_file.read_text(encoding="utf-8").splitlines()), 1)

    def test_timing_receipt_rejects_symlink_and_preserves_existing_parent_dir_mode(self) -> None:
        parent = self.tmp / "shared-parent"
        parent.mkdir(mode=0o755)
        os.chmod(parent, 0o755)
        target = self.tmp / "victim.txt"
        target.write_text("untouched\n", encoding="utf-8")
        os.chmod(target, 0o644)
        link = parent / "timings.jsonl"
        link.symlink_to(target)

        with patch.dict(os.environ, {"KS_TIMINGS_JSONL": str(link)}):
            update._append_timing_receipt({"schemaVersion": 1}, None)
        # Symlink MUST NOT be followed or modified, and existing parent dir MUST keep 0o755.
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched\n")
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(parent).st_mode & 0o777, 0o755)

    def test_phase_timer_pauses_outer_phase_without_double_counting(self) -> None:
        cfg = update.parse_args(
            ["--build", "ocean"],
            explicit_flake=str(self.repo),
            env={},
            stdin_isatty=False,
            system_name="Linux",
            geteuid=lambda: 1000,
        )
        runner = update.UpdateRunner(cfg, local_host="ocean")
        ticks = iter([10.0, 10.1, 10.4, 10.5])
        with patch.object(update.time, "monotonic", side_effect=lambda: next(ticks)):
            with runner._time_phase("activateMs"):
                with runner._time_phase("buildMs"):
                    pass
        # 100ms + 100ms in activateMs, 300ms in buildMs — total 500ms, never double-counted.
        self.assertEqual(int(round(runner._phase_s["activateMs"] * 1000)), 200)
        self.assertEqual(int(round(runner._phase_s["buildMs"] * 1000)), 300)


if __name__ == "__main__":
    unittest.main()
