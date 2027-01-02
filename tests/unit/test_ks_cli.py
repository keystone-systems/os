#!/usr/bin/env python3
"""Unit tests for the stdlib Python `ks` CLI (`packages/ks/ks_cli/`)."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages/ks"))

from ks_cli import main as ks_main  # noqa: E402
from ks_cli import operator_plan, secrets, sudo_session, update  # noqa: E402


class KsCliCoreTests(unittest.TestCase):
    def test_client_fleet_host(self):
        with tempfile.TemporaryDirectory() as td, patch.object(ks_main, "cmd_update") as deploy:
            (Path(td) / "fleet-trust.json").write_text('{"modes":{"client":"boot"}}')
            ks_main.main(["--flake", td, "update", "client", "--boot"])
            self.assertEqual(deploy.call_args.args[0], ["client", "--boot"])
            ks_main.main(["update", "client", "--flake", td])
            self.assertEqual(deploy.call_args.args[0], ["client", "--flake", td])
            with patch.object(ks_main, "SYSTEM_FLAKE_FILE", Path(td) / "pointer"):
                ks_main.SYSTEM_FLAKE_FILE.write_text(td)
                ks_main.main(["update", "client"])
                self.assertEqual(deploy.call_args.args[0], ["client"])
            cfg = update.parse_args(["--host", "client", "--dry-run"], explicit_flake=td, geteuid=lambda: 1000)
            self.assertEqual(cfg.raw_hosts, ("client",))

    @patch("ks_cli.main.cmd_update")
    @patch("ks_cli.main.cmd_update_client", return_value=0)
    def test_client_requires_known_enrollment(self, home, fleet):
        with tempfile.TemporaryDirectory() as td:
            pointer = Path(td) / "pointer"
            policy = Path(td) / "fleet-trust.json"
            with patch.object(ks_main, "SYSTEM_FLAKE_FILE", pointer):
                for location, contents in [
                    (None, None), ("", None), ("relative", None), (td, None),
                    (td, "bad json"), (td, "{}"), (td, '{"modes":null}'),
                ]:
                    with self.subTest(location=location, contents=contents):
                        if location is not None:
                            pointer.write_text(location)
                        if contents is not None:
                            policy.write_text(contents)
                        with self.assertRaises(SystemExit) as error:
                            ks_main.main(["update", "client"])
                        self.assertNotEqual(error.exception.code, 0)
                        home.assert_not_called()
                        fleet.assert_not_called()
                        self.assertEqual(ks_main.main(["update", "--client"]), 0)
                        home.assert_called_once_with([])
                        home.reset_mock()
                policy.write_text('{"modes":{"workstation":"switch"}}')
                self.assertEqual(ks_main.main(["update", "client"]), 0)
                home.assert_called_once_with([])
                fleet.assert_not_called()

    @patch("ks_cli.main.client_is_enrolled", return_value=False)
    @patch("ks_cli.main.os.geteuid", return_value=1000)
    @patch("ks_cli.main.shutil.which", return_value="/bin/ks-home-apply")
    @patch("ks_cli.main.subprocess.run")
    def test_client_reconciles_only_home(self, run, which, geteuid, enrolled):
        run.return_value.returncode = 7
        self.assertEqual(ks_main.main(["update", "client"]), 7)
        run.assert_called_once_with(["ks-home-apply"], check=False)
        for product in ("terminal", "desktop"):
            ks_main.main(["update", "client", "--debug", product, "--build", "--offline"])
            run.assert_called_with(
                ["ks-home-apply", "--flake", f"ks-{product}", "--build", "--offline"], check=False
            )
        for flag in ("--local-build", "--dev"):
            ks_main.main(["update", "--client", flag])
            run.assert_called_with(["ks-home-apply", "--local-build"], check=False)
        run.reset_mock()
        self.assertEqual(ks_main.main(["update", "client", "--dry-run"]), 0)
        run.assert_not_called()

    def test_split_hosts_defaults_and_rejects_malformed(self) -> None:
        self.assertEqual(ks_main.split_hosts(None, "ocean"), ["ocean"])
        self.assertEqual(ks_main.split_hosts("a,b", "ocean"), ["a", "b"])
        for bad in (",a", "a,", "a,,b"):
            with self.assertRaises(SystemExit):
                ks_main.split_hosts(bad, "ocean")

    def test_update_rejects_root_and_never_execs_legacy_bin_ks_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flake = Path(td)
            hook = flake / "bin/ks-update"
            hook.parent.mkdir(parents=True)
            hook.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            hook.chmod(0o755)
            rc = ks_main.cmd_update(["--dry-run"], str(flake), "host", geteuid=lambda: 0)
            self.assertEqual(rc, 1)

            # Even as a normal user, ks owns `update` directly and ignores legacy bin/ks-update.
            rc_user = ks_main.cmd_update(
                ["--dev", "--dry-run", "host"], str(flake), "host", geteuid=lambda: 1000
            )
            self.assertEqual(rc_user, 0)

    def test_activate_rejects_path_outside_nix_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            evil = Path(td) / "evil"
            evil.mkdir()
            with self.assertRaises(SystemExit) as ctx:
                ks_main.cmd_activate([str(evil)])
            self.assertEqual(ctx.exception.code, 1)

    def test_menu_update_entries(self) -> None:
        buf = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            rc = ks_main.cmd_menu(["update", "entries"])
        finally:
            sys.stdout = old_stdout
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "[]")

    def test_secrets_filter_rejects_unattributed_stub(self) -> None:
        bad = "# serial:11111111\nAGE-PLUGIN-YUBIKEY-ONE\nAGE-PLUGIN-YUBIKEY-TWO\n"
        self.assertIsNone(secrets.filter_yubikey_identities(bad, ["11111111"]))

    def test_secrets_filter_keeps_only_connected_serial(self) -> None:
        text = (
            "#       Serial: 11111111, Slot: 1\n"
            "AGE-PLUGIN-YUBIKEY-ONE\n"
            "# serial:22222222\n"
            "AGE-PLUGIN-YUBIKEY-TWO\n"
        )
        filtered = secrets.filter_yubikey_identities(text, ["22222222"])
        assert filtered is not None
        self.assertNotIn("AGE-PLUGIN-YUBIKEY-ONE", filtered)
        self.assertIn("AGE-PLUGIN-YUBIKEY-TWO", filtered)


class KsUpdateCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _parse(self, argv: list[str], **kwargs: object) -> update.Config:
        kwargs.setdefault("explicit_flake", str(self.tmp))
        kwargs.setdefault("env", {})
        kwargs.setdefault("stdin_isatty", False)
        kwargs.setdefault("system_name", "Linux")
        kwargs.setdefault("geteuid", lambda: 1000)
        return update.parse_args(argv, **kwargs)  # type: ignore[arg-type]

    def test_help_advertises_remote_signature(self) -> None:
        with self.assertRaises(update.CliHelpRequested):
            self._parse(["--help"])
        self.assertIn("--remote-signature", update.USAGE)

    def test_update_replans_once_when_origin_advances(self) -> None:
        events = []

        class Runner:
            def __init__(self, cfg, *, local_host):
                events.append("new runner")
                self.first = events.count("new runner") == 1

            def run(self):
                events.append("run")
                if self.first:
                    raise operator_plan.OriginAdvancedError("origin/main advanced")
                return 0

            def cleanup(self):
                events.append("cleanup")

        with patch.object(update, "UpdateRunner", Runner):
            result = update.cmd_update(["nas"], str(self.tmp), "nas", geteuid=lambda: 1000)

        self.assertEqual(result, 0)
        self.assertEqual(events, ["new runner", "run", "cleanup", "new runner", "run", "cleanup"])

    def test_rejects_root_euid(self) -> None:
        with self.assertRaises(update.CliUsageError) as ctx:
            self._parse([], geteuid=lambda: 0)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertIn("do not run 'ks update' as root", str(ctx.exception))

    def test_failed_relock_restores_checkout_and_relocks_after_approval(self) -> None:
        lock = self.tmp / "flake.lock"
        lock.write_text("original")
        runner = update.UpdateRunner(self._parse(["--lock", "--sudo", "nas"]), local_host="nas")
        events = []

        def relock(command, **kwargs):
            self.assertEqual(command[:3], ["nix", "flake", "update"])
            events.append("relock")
            lock.write_text("updated")

        with (
            patch.object(runner, "_sync_repo"),
            patch.object(runner, "_read_current_system", return_value="old"),
            patch.object(runner, "_acquire_sudo", side_effect=lambda: events.append("approval")),
            patch.object(runner, "_should_capture_heartbeat", return_value=False),
            patch.object(runner, "_build_host", side_effect=RuntimeError("build failed")),
            patch.object(update.subprocess, "run", side_effect=relock),
        ):
            with self.assertRaisesRegex(RuntimeError, "build failed"):
                runner.run()
        self.assertEqual(events, ["approval", "relock"])
        self.assertEqual(lock.read_text(), "original")

    def test_generation_reads_overlap_and_preserve_target_order(self) -> None:
        runner = update.UpdateRunner(self._parse(["--sudo", "a,b"]), local_host="nas")
        runner.hosts = ["a", "b"]
        runner.modes = {"a": "switch", "b": "boot"}
        rendezvous = threading.Barrier(2)

        def read(host):
            rendezvous.wait(timeout=3)
            return f"{host}-generation"

        with (
            patch.object(runner, "_read_current_system", side_effect=read),
            patch.object(runner, "_read_staged_system", side_effect=read),
            patch.object(runner.integration, "plan_hosts", wraps=runner.integration.plan_hosts) as plan,
        ):
            runner._compute_plans()
        self.assertEqual(plan.call_args.args[1], [
            ("a", "switch", "a-generation", "unknown"),
            ("b", "boot", "unknown", "b-generation"),
        ])

    def test_preapproval_signed_cache_probes_overlap_without_realizing(self) -> None:
        runner = update.UpdateRunner(self._parse(["--wait-ci", "a,b"]), local_host="nas")
        runner.hosts = ["a", "b"]
        runner.plans = {host: update.HostPlan(True, "changed") for host in runner.hosts}
        rendezvous = threading.Barrier(2)

        def verify(*, repo_root, host, realize):
            self.assertFalse(realize)
            rendezvous.wait(timeout=3)
            return f"/nix/store/{host}"

        with (
            patch.object(update.signed_cache, "resolve_os_closure", side_effect=verify),
            patch.object(runner, "_git_head", return_value="revision"),
            patch.object(runner.integration, "wait_for_ci") as wait,
        ):
            runner._wait_for_ci_if_needed()
        self.assertEqual(runner._signed_os_closures, {"a": "/nix/store/a", "b": "/nix/store/b"})
        wait.assert_not_called()

    def test_sudo_approval_precedes_build_publish_and_noninteractive_activation(self) -> None:
        events = []
        revision = "a" * 40
        path = "/nix/store/new-system"
        test = self

        class Integration(update.DefaultIntegration):
            nix_cache_args = ("--option", "substituters", "https://cache.example.com")

            def publish_closures(self, repo_root, closures, built_revision, *, stderr):
                test.assertEqual(closures, {"nas": path} if "record nas" not in events else {"edge": path})
                test.assertEqual(built_revision, revision)
                test.assertEqual(os.environ.get("KS_UPDATE_WALK_AWAY"), "1")
                events.append("publish")

            def pre_remote_activate(self, repo_root, host, target, ssh_opts):
                test.assertEqual(os.environ.get("KS_UPDATE_WALK_AWAY"), "1")
                test.assertIn("BatchMode=yes", ssh_opts)
                events.append("pre-activate")

            def post_update(self, *args, **kwargs):
                test.assertEqual(os.environ.get("KS_UPDATE_WALK_AWAY"), "1")
                test.assertFalse(sys.stdin.isatty())
                test.assertEqual(os.read(0, 1), b"")
                events.append("post-update")

            def record_os(self, repo_root, host, **kwargs):
                events.append(f"record {host}")

        runner = update.UpdateRunner(
            self._parse(["--sudo", "nas,edge"]), local_host="nas", integration=Integration()
        )
        runner.revision = revision
        self.addCleanup(runner.cleanup)
        receipt = self.tmp / "timing.jsonl"

        def build(host):
            self.assertEqual(events[:2], ["sudo edge", "sudo nas"])
            self.assertTrue(runner._walk_away)
            events.append(f"build {host}")
            return path

        def copy(cmd, **kwargs):
            self.assertIn("--substitute-on-destination", cmd)
            self.assertIn("https://cache.example.com", cmd)
            self.assertEqual(cmd[-2:], ["ssh-ng://edge", path])
            events.append("copy edge")
            return ""

        with (
            patch.dict(os.environ, {"KS_TIMINGS_JSONL": str(receipt), "KS_UPDATE_WALK_AWAY": "original"}),
            patch.object(runner, "_read_current_system", return_value="old"),
            patch.object(runner.sudo, "open", side_effect=lambda *a, **kw: events.append("sudo edge") or 0),
            patch.object(runner.sudo, "hold_local", side_effect=lambda: events.append("sudo nas") or 0),
            patch.object(runner.sudo, "has", return_value=True),
            patch.object(runner.sudo, "run", side_effect=lambda *a: (events.append("activate edge") or 0, "")),
            patch.object(runner, "_activate_local", side_effect=lambda *a: events.append("activate nas")),
            patch.object(runner, "_build_host_inner", side_effect=build),
            patch.object(runner, "_pin_remote_gcroot"),
            patch.object(runner, "_run_nix_checked", side_effect=copy),
            patch.object(update.signed_cache, "_resolve_clean_git_rev", return_value=revision),
        ):
            self.assertEqual(runner._run_update(), 0)
            self.assertEqual(os.environ["KS_UPDATE_WALK_AWAY"], "original")
        self.assertEqual(events, [
            "sudo edge", "sudo nas", "build nas", "publish", "activate nas", "record nas",
            "build edge", "publish", "copy edge", "pre-activate", "activate edge", "record edge", "post-update",
        ])
        phases = json.loads(receipt.read_text())["phasesMs"]
        self.assertLessEqual(phases["approvalReadyMs"], phases["approvalAcceptedMs"])
        self.assertLessEqual(phases["approvalAcceptedMs"], phases["totalMs"])
        self.assertIn("publishCacheMs", phases)

    def test_unavailable_upfront_sudo_fails_before_build(self) -> None:
        runner = update.UpdateRunner(self._parse(["--sudo", "edge"]), local_host="nas")
        self.addCleanup(runner.cleanup)
        with (
            patch.object(runner, "_read_current_system", return_value="old"),
            patch.object(runner.sudo, "open", return_value=2),
            patch.object(runner, "_build_host") as build,
            self.assertRaisesRegex(RuntimeError, "sudo authentication failed on edge"),
        ):
            runner._run_update()
        build.assert_not_called()
        self.assertIsNone(runner._phase_s["approvalAcceptedMs"])

    def test_lost_remote_sudo_session_never_falls_back_to_ssh(self) -> None:
        runner = update.UpdateRunner(self._parse(["--sudo", "edge"]), local_host="nas")
        with (
            patch.object(runner.sudo, "has", return_value=False),
            patch.object(update.subprocess, "run") as run,
            patch.object(runner, "_copy_remote_closure") as copy,
            self.assertRaisesRegex(RuntimeError, "lost the held sudo session on edge"),
        ):
            runner._activate_remote("edge", "/nix/store/closure", "switch")
        run.assert_not_called()
        copy.assert_not_called()

    def test_local_activation_uses_noninteractive_sudo(self) -> None:
        runner = update.UpdateRunner(self._parse(["--sudo", "nas"]), local_host="nas")
        with (
            patch.object(update.shutil, "which", return_value=None),
            patch.object(update.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            runner._activate_local("/nix/store/closure", "switch")
        self.assertGreaterEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:2], ["sudo", "-n"])

    def test_signed_failure_after_approval_writes_receipt_without_prompting(self) -> None:
        (self.tmp / "fleet-trust.json").write_text(
            '{"operatorApproval":true,"modes":{"nas":"switch"}}'
        )
        runner = update.UpdateRunner(self._parse(["--signed-plan", "nas"]), local_host="nas")
        runner.operator_client = sys.executable
        receipt = self.tmp / "timings.jsonl"
        stderr = io.StringIO()

        def reject(ctx):
            ctx.on_approval_ready()
            ctx.on_approval_accepted()
            raise operator_plan.HostApplyError("nas", "verify", "verify failed")

        with (
            patch.dict(os.environ, {"KS_TIMINGS_JSONL": str(receipt)}),
            patch.object(sys, "stderr", stderr),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=AssertionError("post-approval prompt")),
            patch.object(update.subprocess, "check_output", return_value="revision"),
            patch.object(runner, "_read_current_system", return_value="old"),
            patch.object(runner, "_capture_fleet_heartbeats", return_value={}),
            patch.object(operator_plan, "operator_update", side_effect=reject),
        ):
            self.assertEqual(runner._run_update(), 1)
        self.assertIn(f"ks update --flake {self.tmp} --signed-plan nas", stderr.getvalue())
        record = json.loads(receipt.read_text())
        self.assertEqual(record["exitCode"], 1)
        phases = record["phasesMs"]
        self.assertLessEqual(phases["approvalReadyMs"], phases["approvalAcceptedMs"])

    def test_auto_publish_skips_disabled_offline_or_changed_revision(self) -> None:
        for flags, revision in (
            (["--no-publish-cache"], "built"),
            (["--offline"], "built"),
            ([], "changed"),
            ([], None),
        ):
            with self.subTest(flags=flags, revision=revision):
                runner = update.UpdateRunner(self._parse([*flags, "nas"]), local_host="nas")
                runner._new_closures["nas"] = "/nix/store/closure"
                runner.revision = "built"
                with (
                    patch.object(runner.integration, "publish_closures") as publish,
                    patch.object(update.signed_cache, "_resolve_clean_git_rev", return_value=revision),
                ):
                    runner._publish_built_closures()
                publish.assert_not_called()

    def test_auto_publish_failure_does_not_abort_update(self) -> None:
        runner = update.UpdateRunner(self._parse(["nas"]), local_host="nas")
        runner._new_closures["nas"] = "/nix/store/closure"
        runner.revision = "built"
        with (
            patch.object(runner.integration, "publish_closures", side_effect=SystemExit(1)) as hook,
            patch.object(update.signed_cache, "_resolve_clean_git_rev", return_value="built"),
            patch.object(update, "warn") as warn,
        ):
            runner._publish_built_closures()
        hook.assert_called_once()
        warn.assert_called_once_with("cache publication failed; continuing update")

    def test_enrolled_unsigned_activation_requires_explicit_sudo(self) -> None:
        (self.tmp / "fleet-trust.json").write_text(json.dumps({
            "operatorApproval": True, "modes": {"nas": "switch"},
        }))
        runner = update.UpdateRunner(self._parse(["--dev", "nas"]), local_host="nas")
        with self.assertRaisesRegex(RuntimeError, "requires explicit --sudo"):
            runner._resolve_targets_and_modes()

    def test_unknown_option_rejected_before_double_dash(self) -> None:
        with self.assertRaises(update.CliUsageError) as ctx:
            self._parse(["--bogus-flag", "ocean"])
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("unknown option: --bogus-flag", str(ctx.exception))

    def test_extra_args_forwarded_after_double_dash(self) -> None:
        cfg = self._parse(["--dev", "ocean", "--", "--show-trace", "--option", "foo", "bar"])
        self.assertTrue(cfg.dev_mode)
        self.assertEqual(cfg.raw_hosts, ("ocean",))
        self.assertEqual(cfg.extra_args, ("--show-trace", "--option", "foo", "bar"))

    def test_headless_ssh_terminal_falls_back_to_sudo(self) -> None:
        cfg = self._parse(
            ["ocean"],
            env={"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"},
            stdin_isatty=True,
        )
        self.assertTrue(cfg.ordinary_ssh)
        self.assertTrue(cfg.headless_fallback_notice)

    def test_termius_and_tmux_attached_ssh_trigger_remote_fallback(self) -> None:
        cfg_termius = self._parse(
            ["ocean"],
            env={"DISPLAY": ":0", "TERM_PROGRAM": "Termius"},
            stdin_isatty=True,
        )
        self.assertTrue(cfg_termius.ordinary_ssh)
        self.assertTrue(cfg_termius.headless_fallback_notice)

        tmux_clients = subprocess.CompletedProcess(
            ["tmux", "list-clients", "-F", "#{client_pid}"],
            0,
            stdout="4242\n",
            stderr="",
        )
        with (
            patch("ks_cli.remote_terminal.subprocess.run", return_value=tmux_clients),
            patch(
                "ks_cli.remote_terminal._read_proc_environ",
                return_value={"SSH_CONNECTION": "100.64.0.1 5555 100.64.0.2 22"},
            ),
        ):
            cfg_tmux_ssh = self._parse(
                ["ocean"],
                env={"DISPLAY": ":0", "TMUX": "/tmp/tmux-1000/default,123,0"},
                stdin_isatty=True,
            )
        self.assertTrue(cfg_tmux_ssh.ordinary_ssh)
        self.assertTrue(cfg_tmux_ssh.headless_fallback_notice)

        with (
            patch("ks_cli.remote_terminal.subprocess.run", return_value=tmux_clients),
            patch(
                "ks_cli.remote_terminal._read_proc_environ",
                return_value={"DISPLAY": ":0"},
            ),
        ):
            cfg_tmux_local = self._parse(
                ["ocean"],
                env={"DISPLAY": ":0", "TMUX": "/tmp/tmux-1000/default,123,0"},
                stdin_isatty=True,
            )
        self.assertFalse(cfg_tmux_local.ordinary_ssh)
        self.assertFalse(cfg_tmux_local.headless_fallback_notice)

    def test_remote_ssh_enrolled_fleet_falls_back_without_yubikey(self) -> None:
        (self.tmp / "fleet-trust.json").write_text(
            json.dumps({"operatorApproval": True, "modes": {"ocean": "switch"}}),
            encoding="utf-8",
        )

        class ServiceIntegration(update.DefaultIntegration):
            service_host = "ocean"

            def plan_hosts(self, repo_root, targets, **kwargs):
                return {
                    h: {
                        "os_needed": False,
                        "os_reason": "services-only",
                        "svc_supported": True,
                        "svc_components": ("core",),
                        "svc_reasons": {"core": "changed"},
                    }
                    for h, *_ in targets
                }

        for argv in (["--services-only", "--dry-run", "ocean"], ["--dry-run", "ocean"]):
            with self.subTest(argv=argv):
                cfg = self._parse(
                    argv,
                    env={"SSH_CONNECTION": "100.64.0.1 1234 100.64.0.2 22"},
                    stdin_isatty=True,
                )
                self.assertTrue(cfg.ordinary_ssh)
                self.assertTrue(cfg.headless_fallback_notice)
                self.assertFalse(cfg.signed_plan)
                runner = update.UpdateRunner(
                    cfg,
                    local_host="ncrmro-workstation",
                    integration=ServiceIntegration(),
                )
                self.addCleanup(runner.cleanup)
                stderr_buf = io.StringIO()
                with (
                    patch.object(
                        update.operator_plan,
                        "select_connected_operator_key",
                        side_effect=AssertionError("must not select local USB YubiKey on remote SSH"),
                    ),
                    patch.object(runner, "_read_current_system", return_value="/nix/store/cur"),
                    patch.object(sys, "stderr", stderr_buf),
                ):
                    rc = runner._run_update_inner()
                self.assertEqual(rc, 0)
                self.assertFalse(runner.signed_plan)
                self.assertIn("remote SSH/headless terminal detected", stderr_buf.getvalue())

        # Live (non-dry-run) activation on an enrolled fleet requires deliberate affirmative
        # confirmation (`[y/N]`) and fails closed on empty Enter or `n` without calling _acquire_sudo.
        for reply in ("", "n"):
            with self.subTest(reply=reply):
                cfg_live = self._parse(
                    ["--services-only", "ocean"],
                    env={"SSH_CONNECTION": "100.64.0.1 1234 100.64.0.2 22"},
                    stdin_isatty=True,
                )
                runner_live = update.UpdateRunner(
                    cfg_live,
                    local_host="ncrmro-workstation",
                    integration=ServiceIntegration(),
                )
                self.addCleanup(runner_live.cleanup)
                stderr_live = io.StringIO()
                with (
                    patch.object(sys.stdin, "isatty", return_value=True),
                    patch("builtins.input", return_value=reply),
                    patch.object(runner_live, "_acquire_sudo", side_effect=AssertionError("must not acquire sudo on decline")),
                    patch.object(sys, "stderr", stderr_live),
                ):
                    rc_declined = runner_live._run_update_inner()
                self.assertEqual(rc_declined, 1)
                self.assertIn("continue with --sudo without hardware-key approval? [y/N]", stderr_live.getvalue())

    def test_remote_ssh_respects_explicit_signed_or_hardware_key_on_enrolled_fleet(self) -> None:
        (self.tmp / "fleet-trust.json").write_text(
            json.dumps({"operatorApproval": True, "modes": {"ocean": "switch"}}),
            encoding="utf-8",
        )
        remote_env = {"SSH_CONNECTION": "100.64.0.1 1234 100.64.0.2 22"}

        for flag in ("--signed-plan", "--remote-signature"):
            with self.subTest(flag=flag):
                cfg = self._parse([flag, "ocean"], env=remote_env, stdin_isatty=True)
                self.assertFalse(cfg.ordinary_ssh)
                self.assertTrue(cfg.signed_plan)
                self.assertFalse(cfg.headless_fallback_notice)
                runner = update.UpdateRunner(cfg, local_host="ncrmro-workstation")
                runner.operator_client = sys.executable
                self.addCleanup(runner.cleanup)
                with patch.object(update.subprocess, "check_output", return_value="deadbeef"):
                    runner._resolve_targets_and_modes()
                self.assertTrue(runner.signed_plan)

        for flag in ("--hardware-key-ssh", "--dev"):
            with self.subTest(flag=flag):
                cfg = self._parse([flag, "ocean"], env=remote_env, stdin_isatty=True)
                self.assertFalse(cfg.ordinary_ssh)
                runner = update.UpdateRunner(cfg, local_host="ncrmro-workstation")
                self.addCleanup(runner.cleanup)
                with self.assertRaisesRegex(RuntimeError, "requires explicit --sudo"):
                    runner._resolve_targets_and_modes()

    def test_headless_does_not_override_explicit_signed_plan_or_dev(self) -> None:
        cfg_signed = self._parse(
            ["--signed-plan", "ocean"],
            env={"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"},
            stdin_isatty=True,
        )
        self.assertFalse(cfg_signed.ordinary_ssh)
        self.assertTrue(cfg_signed.signed_plan)
        self.assertFalse(cfg_signed.headless_fallback_notice)

        cfg_dev = self._parse(
            ["--dev", "ocean"],
            env={"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"},
            stdin_isatty=True,
        )
        self.assertFalse(cfg_dev.ordinary_ssh)
        self.assertFalse(cfg_dev.headless_fallback_notice)

    def test_services_only_defaults_to_signed_and_respects_sudo(self) -> None:
        cfg = self._parse(["--services-only"])
        self.assertTrue(cfg.signed_plan)
        self.assertTrue(cfg.services_only)

        cfg_sudo = self._parse(["--services-only", "--sudo", "ocean"])
        self.assertFalse(cfg_sudo.signed_plan)
        self.assertTrue(cfg_sudo.ordinary_ssh)

    def test_prepare_rejects_incompatible_flags(self) -> None:
        for flag in ("--dry-run", "--sudo", "--dev", "--boot", "--os-only", "--services-only", "--offline"):
            with self.subTest(flag=flag):
                with self.assertRaises(update.CliUsageError):
                    self._parse(["--prepare", flag])

    def test_review_requires_diff(self) -> None:
        with self.assertRaises(update.CliUsageError):
            self._parse(["--review", "ocean"])

    def test_diff_sets_dry_run_and_no_write_lock_file(self) -> None:
        cfg = self._parse(["--diff", "--review", "ocean"])
        self.assertTrue(cfg.preview)
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.review_mode, "rules")
        self.assertEqual(cfg.extra_args, ("--no-write-lock-file",))


class KsUpdateIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        env_patch = patch.dict(os.environ, {"KS_TIMINGS_JSONL": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_load_integration_does_not_write_pycache(self) -> None:
        integ_dir = self.tmp / "lib/ks_update"
        integ_dir.mkdir(parents=True)
        (integ_dir / "integration.py").write_text(
            "KS_UPDATE_API = 1\n"
            "class Custom:\n"
            "    fleet = 'example/custom'\n"
            "    service_host = 'nas'\n"
            "    nix_cache_args = ()\n"
            "    def plan_hosts(self, repo_root, targets, **kw):\n"
            "        return {h: {'os_needed': False, 'os_reason': 'unchanged', 'svc_supported': h == 'nas', 'svc_components': ('core',) if h == 'nas' else ()} for h, *_ in targets}\n"
            "def get_integration():\n"
            "    return Custom()\n",
            encoding="utf-8",
        )
        integ = update.load_integration(self.tmp)
        self.assertEqual(integ.fleet, "example/custom")
        self.assertEqual(integ.service_host, "nas")
        self.assertFalse((integ_dir / "__pycache__").exists())

    def test_services_only_rejects_non_service_host_and_defaults_to_service_host(self) -> None:
        (self.tmp / "fleet-trust.json").write_text(
            json.dumps({"operatorApproval": True, "modes": {"nas": "switch", "edge": "switch"}}),
            encoding="utf-8",
        )
        integ_dir = self.tmp / "lib/ks_update"
        integ_dir.mkdir(parents=True)
        (integ_dir / "integration.py").write_text(
            "KS_UPDATE_API = 1\n"
            "class Custom:\n"
            "    fleet = 'example/custom'\n"
            "    service_host = 'nas'\n"
            "    nix_cache_args = ()\n"
            "    def plan_hosts(self, repo_root, targets, **kw):\n"
            "        return {h: {'os_needed': False, 'os_reason': 'services-only', 'svc_supported': True, 'svc_components': ('core',), 'svc_reasons': {'core': 'forced'}} for h, *_ in targets}\n"
            "def get_integration():\n"
            "    return Custom()\n",
            encoding="utf-8",
        )
        # Wrong host rejected with exit 2.
        cfg_bad = update.parse_args(
            ["--services-only", "--sudo", "--dry-run", "edge"],
            explicit_flake=str(self.tmp),
            stdin_isatty=False,
            geteuid=lambda: 1000,
        )
        runner_bad = update.UpdateRunner(cfg_bad, local_host="nas")
        try:
            with self.assertRaises(SystemExit) as ctx:
                runner_bad.run()
            self.assertEqual(ctx.exception.code, 2)
        finally:
            runner_bad.cleanup()

        # Default host resolves to service_host (`nas`).
        cfg_ok = update.parse_args(
            ["--services-only", "--sudo", "--dry-run"],
            explicit_flake=str(self.tmp),
            stdin_isatty=False,
            geteuid=lambda: 1000,
        )
        runner_ok = update.UpdateRunner(cfg_ok, local_host="nas")
        try:
            self.assertEqual(runner_ok.run(), 0)
            self.assertEqual(runner_ok.hosts, ["nas"])
            self.assertFalse(runner_ok.plans["nas"].os_needed)
            self.assertEqual(runner_ok.plans["nas"].svc_components, ("core",))
        finally:
            runner_ok.cleanup()

    def _local_service_runner(self, integration: Any, *args: str) -> update.UpdateRunner:
        (self.tmp / "fleet-trust.json").write_text(
            json.dumps({"operatorApproval": True, "modes": {"nas": "switch"}}),
            encoding="utf-8",
        )
        cfg = update.parse_args(
            [*args, "nas"], explicit_flake=str(self.tmp),
            stdin_isatty=False, geteuid=lambda: 1000,
        )
        runner = update.UpdateRunner(cfg, local_host="workstation", integration=integration)
        runner.operator_client = sys.executable
        self.addCleanup(runner.cleanup)
        return runner

    def test_signed_local_only_services_skip_ssh_and_key_selection(self) -> None:
        # Same API shape as ks-config: an optional, idempotent apply-only hook.
        integ_dir = self.tmp / "lib/ks_update"
        integ_dir.mkdir(parents=True)
        (integ_dir / "integration.py").write_text(
            "KS_UPDATE_API = 1\n"
            "class ApplyOnly:\n"
            "    service_host = 'nas'\n"
            "    def plan_hosts(self, repo_root, targets, **kwargs):\n"
            "        return {'nas': {'os_needed': True, 'svc_supported': True}}\n"
            "    def apply_local_services(self, repo_root, host, *, stderr):\n"
            "        (repo_root / 'local-services-applied').write_text(host)\n"
            "def get_integration():\n"
            "    return ApplyOnly()\n",
            encoding="utf-8",
        )

        runner = self._local_service_runner(None, "--services-only")
        with (
            patch.object(runner, "_sync_repo"),
            patch.object(update.subprocess, "check_output", return_value="revision"),
            patch.object(operator_plan, "diagnose_clean_head", return_value=None) as clean_head,
            patch.object(runner, "_ssh_setup", side_effect=AssertionError("SSH probe")),
            patch.object(runner, "select_operator_key", side_effect=AssertionError("YubiKey")),
        ):
            self.assertEqual(runner.run(), 0)
        clean_head.assert_called_once()
        self.assertEqual((self.tmp / "local-services-applied").read_text(), "nas")

    def test_signed_completion_rechecks_pending_local_services(self) -> None:
        class Integration(update.DefaultIntegration):
            service_host = "nas"
            pending = True
            calls = 0

            def plan_hosts(self, repo_root, targets, **kwargs):
                return {
                    "nas": update.HostPlan(
                        False, "unchanged", svc_supported=True, svc_components=("core",), svc_tree="tree",
                    ),
                }

            def has_local_services(self, host):
                return self.pending

            def apply_local_services(self, repo_root, host, *, stderr):
                self.calls += 1
                self.pending = False

            def on_signed_applied(self, repo_root, host, target, closure, *, plan, state_dir, stderr):
                self.apply_local_services(repo_root, host, stderr=stderr)

        for result in (0, 1):
            with self.subTest(signed_result=result):
                integration = Integration()
                runner = self._local_service_runner(integration, "--services-only")

                def signed_update(ctx):
                    self.assertEqual(ctx.hosts, ["nas"])
                    self.assertEqual(ctx.targets["nas"].svc_components, ("core",))
                    self.assertEqual(integration.calls, 0)
                    if result == 0:
                        ctx.on_applied("nas", ctx.targets["nas"], None)
                    return result

                with (
                    patch.object(runner, "_sync_repo"),
                    patch.object(update.subprocess, "check_output", return_value="revision"),
                    patch.object(runner, "_capture_fleet_heartbeats", return_value={}),
                    patch.object(operator_plan, "operator_update", side_effect=signed_update),
                ):
                    self.assertEqual(runner.run(), result)
                self.assertEqual(integration.calls, int(result == 0))

    def test_legacy_integration_and_default_have_no_pending_local_services(self) -> None:
        class Legacy:
            service_host = "nas"

            def plan_hosts(self, repo_root, targets, **kwargs):
                return {"nas": update.HostPlan(False, "unchanged", svc_supported=True)}

        default = update.DefaultIntegration()
        for integration in (update._IntegrationAdapter(Legacy(), default), default):
            with self.subTest(integration=type(integration).__name__):
                runner = self._local_service_runner(integration, "--signed-plan")
                with (
                    patch.object(runner, "_sync_repo"),
                    patch.object(update.subprocess, "check_output", return_value="revision"),
                    patch.object(runner, "_read_current_system", return_value="/nix/store/current"),
                    patch.object(runner, "_capture_fleet_heartbeats", return_value={}),
                    patch.object(operator_plan, "operator_update", return_value=0) as signed_update,
                ):
                    self.assertEqual(runner.run(), 0)
                ctx = signed_update.call_args.args[0]
                self.assertEqual(ctx.hosts, ["nas"])
                self.assertFalse(ctx.local_services_eligible)

    def test_normal_signed_switch_still_fails_closed_on_os_probe_failure(self) -> None:
        class Integration(update.DefaultIntegration):
            def has_local_services(self, host):
                return True

            def apply_local_services(self, repo_root, host, *, stderr):
                raise AssertionError("local work must wait for successful OS planning")

        runner = self._local_service_runner(Integration(), "--signed-plan")
        with (
            patch.object(runner, "_sync_repo"),
            patch.object(update.subprocess, "check_output", return_value="revision"),
            patch.object(runner, "_ssh_setup", return_value=("nas", [])) as ssh,
            patch.object(update.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
            patch.object(operator_plan, "operator_update", side_effect=AssertionError("continued after probe failure")),
            self.assertRaises(SystemExit) as error,
        ):
            runner.run()
        ssh.assert_called_once_with("nas")
        self.assertEqual(error.exception.code, 1)


class KsOperatorPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "--allow-empty",
                "-qm",
                "baseline",
            ],
            check=True,
        )
        self.revision = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(
            ["git", "-C", str(self.repo), "update-ref", "refs/remotes/origin/main", self.revision],
            check=True,
        )
        self.closures: dict[str, Path] = {}
        for h in ("server", "client"):
            cdir = self.tmp / h
            (cdir / "etc/keystone").mkdir(parents=True)
            self._write_policy(
                cdir,
                {
                    "revision": self.revision,
                    "name": h,
                    "fleet": "example/fleet",
                    "mode": "boot" if h == "client" else "switch",
                    "enrollment": "a" * 64,
                    "datasets": {},
                },
            )
            self.closures[h] = cdir

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _write_policy(closure: Path, data: dict[str, Any]) -> None:
        (closure / "etc/keystone/operator-fleet.json").write_text(
            json.dumps(data), encoding="utf-8"
        )

    def _make_ctx(
        self,
        log: list[str],
        *,
        hosts: tuple[str, ...] = ("server", "client"),
        os_needed: dict[str, bool] | None = None,
        svc_components: dict[str, tuple[str, ...]] | None = None,
        service_host: str | None = None,
        offline: bool = False,
        check_auth: bool = False,
        prepare_only: bool = False,
        remote_signature: bool = False,
        fail_on: str | None = None,
        bad_service_receipt: bool = False,
        installed_policies: dict[str, dict[str, Any]] | None = None,
        deferred_hosts: set[str] | None = None,
        captured_requests: list[tuple[str, dict[str, Any]]] | None = None,
        fail_build: bool = False,
        remote_signer_supports_deferred: bool = False,
        substitute_built_closure: dict[str, str] | None = None,
    ) -> operator_plan.OperatorContext:
        needed = os_needed if os_needed is not None else {h: True for h in hosts}
        svcs = svc_components or {}
        deferred_set = deferred_hosts or set()
        targets = {
            h: operator_plan.HostTarget(
                mode="boot" if h == "client" else "switch",
                os_needed=needed.get(h, True),
                svc_components=svcs.get(h, ()),
                svc_tree=("f" * 64) if svcs.get(h) else None,
            )
            for h in hosts
        }

        def op_req(h: str, payload: Any) -> dict[str, Any]:
            op = payload["op"]
            log.append(f"{op} {h}")
            if captured_requests is not None:
                captured_requests.append((h, dict(payload)))
            if f"{op} {h}" == fail_on:
                raise RuntimeError("injected failure")
            mode = "boot" if h == "client" else "switch"
            if op == "cancel":
                return {"cancelled": h}
            if op in ("status", "prepare", "probe"):
                res: dict[str, Any] = {
                    "name": h,
                    "mode": mode,
                    "enrollment": "a" * 64,
                    "datasets": {},
                    "current": "old",
                    "staged": "old",
                    "booted": "old",
                    "fleet": "example/fleet",
                    "protocol": "keystone-operator-os-v1",
                }
                if h in deferred_set:
                    res["deferred"] = True
                if service_host is not None:
                    res["updates"] = operator_plan.PROTOCOL_UPDATE
                    if h == service_host:
                        res["services"] = True
                if op != "status":
                    res["nonce"] = h
                return res
            if op == "check":
                return {"authenticated": h}
            if op == "verify":
                if h in deferred_set:
                    return {"verified": h, "pendingBuild": True}
                return {"verified": h}
            if op == "apply":
                p = str(self.closures[h]) if targets[h].os_needed else "old"
                receipt: dict[str, Any] = {"applied": h, "mode": mode, "staged": p, "current": p}
                if h == service_host and targets[h].svc_components:
                    if bad_service_receipt:
                        receipt["services"] = {"tree": "0" * 64, "components": []}
                    else:
                        receipt["services"] = {
                            "tree": targets[h].svc_tree,
                            "components": list(targets[h].svc_components),
                        }
                return receipt
            raise AssertionError(op)

        def eval_closures(hs: list[str] | tuple[str, ...]) -> dict[str, str]:
            log.append(f"eval {','.join(hs)}")
            return {h: str(self.closures[h]) for h in hs}

        def batch_build(hs: list[str] | tuple[str, ...]) -> dict[str, str]:
            log.append(f"batch_build {','.join(hs)}")
            if fail_build:
                raise RuntimeError("build failed")
            return {
                h: (substitute_built_closure or {}).get(h, str(self.closures[h]))
                for h in hs
            }

        return operator_plan.OperatorContext(
            repo_root=self.repo,
            fleet="example/fleet",
            revision=self.revision,
            local_host="client",
            hosts=hosts,
            targets=targets,
            offline=offline,
            check_auth=check_auth,
            prepare_only=prepare_only,
            remote_signature=remote_signature,
            remote_signer_supports_deferred=remote_signer_supports_deferred,
            operator_request=op_req,
            select_operator_key=lambda: (log.append("select_key") or "/home/test/.ssh/id_ed25519_sk_test"),
            sign_plan=lambda _k, p: (log.append("sign") or {"message": json.dumps(p, indent=2) + "\n", "signature": "sig"}),
            digest_closure=lambda _p: "0" * 64,
            evaluate_closures=eval_closures if deferred_set else None,
            build_changed_fleet=batch_build,
            build_host=lambda h: (log.append(f"build {h}") or str(self.closures[h])),
            copy_closure=lambda h, _p, off: log.append(f"copy {h} offline={off}"),
            clean_head=lambda _r, _rev, _o: True,
            read_installed_policy=(lambda h: (installed_policies or {}).get(h)) if installed_policies else None,
            service_host=service_host,
            package_services=(lambda _r, _rev: [["k8s-cluster/app.yaml", "100644", ""]]) if service_host else None,
            on_applied=lambda h, t, _c: log.append(f"applied {h} os={t.os_needed} svc={','.join(t.svc_components)}"),
            now_fn=lambda: 1_700_000_000,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    def test_key_selection_deferred_until_after_build_and_copy(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log)
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertEqual(
            log,
            [
                "status server",
                "status client",
                "batch_build server,client",
                "copy server offline=False",
                "select_key",
                "prepare server",
                "prepare client",
                "sign",
                "verify server",
                "verify client",
                "apply server",
                "applied server os=True svc=",
                "apply client",
                "applied client os=True svc=",
            ],
        )

    def test_approve_before_build_signs_and_verifies_before_building(self) -> None:
        log: list[str] = []
        captured: list[tuple[str, dict[str, Any]]] = []
        ctx = self._make_ctx(
            log,
            deferred_hosts={"server", "client"},
            captured_requests=captured,
        )
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertEqual(
            log,
            [
                "status server",
                "status client",
                "eval server,client",
                "select_key",
                "prepare server",
                "prepare client",
                "sign",
                "verify server",
                "verify client",
                "batch_build server,client",
                "copy server offline=False",
                "apply server",
                "applied server os=True svc=",
                "apply client",
                "applied client os=True svc=",
            ],
        )
        verify_reqs = [req for _h, req in captured if req["op"] == "verify"]
        plan_obj = json.loads(verify_reqs[0]["message"])
        self.assertEqual(plan_obj["expires"] - plan_obj["issued"], operator_plan.DEFERRED_PLAN_TTL_SECONDS)
        self.assertTrue(plan_obj["attestor"].startswith("ssh-ed25519 "))
        for target in plan_obj["targets"]:
            self.assertEqual(target["closure"], str(self.closures[target["name"]]))
            self.assertIsNone(target["digest"])
        for req in verify_reqs:
            self.assertNotIn("closure", req)
            self.assertNotIn("attestation", req)
        apply_reqs = {h: req for h, req in captured if req["op"] == "apply"}
        for h in ("server", "client"):
            self.assertNotIn("closure", apply_reqs[h])
            self.assertTrue(
                apply_reqs[h]["attestation"].startswith("-----BEGIN SSH SIGNATURE-----")
            )

    def test_approve_before_build_rejects_substituted_closure_and_cancels(self) -> None:
        alt_dir = self.repo.parent / "alt-server"
        (alt_dir / "etc/keystone").mkdir(parents=True)
        (alt_dir / "etc/keystone/operator-fleet.json").write_text(
            json.dumps(
                {
                    "name": "server",
                    "mode": "switch",
                    "fleet": "example/fleet",
                    "revision": self.revision,
                    "enrollment": "a" * 64,
                    "datasets": {},
                }
            ),
            encoding="utf-8",
        )
        log: list[str] = []
        ctx = self._make_ctx(
            log,
            deferred_hosts={"server", "client"},
            substitute_built_closure={"server": str(alt_dir)},
        )
        with self.assertRaisesRegex(operator_plan.OperatorPlanError, "does not match approved closure"):
            operator_plan.operator_update(ctx)
        self.assertIn("cancel server", log)
        self.assertIn("cancel client", log)
        self.assertNotIn("apply server", log)

    def test_approve_before_build_cancels_on_build_failure(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(
            log,
            deferred_hosts={"server", "client"},
            fail_build=True,
        )
        with self.assertRaisesRegex(RuntimeError, "build failed"):
            operator_plan.operator_update(ctx)
        self.assertIn("verify server", log)
        self.assertIn("verify client", log)
        self.assertIn("cancel server", log)
        self.assertIn("cancel client", log)
        self.assertNotIn("apply server", log)
        self.assertNotIn("apply client", log)

    def test_origin_advance_at_direct_apply_boundary_does_not_replan(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log)
        ctx.checkout_diagnostic = lambda *_: (
            "origin/main advanced to bbbbbbbbbbbb" if "verify client" in log else None
        )

        with self.assertRaisesRegex(operator_plan.OperatorPlanError, "before apply") as error:
            operator_plan.operator_update(ctx)
        self.assertNotIsInstance(error.exception, operator_plan.OriginAdvancedError)
        self.assertIn("cancel server", log)
        self.assertIn("cancel client", log)
        self.assertNotIn("apply server", log)

    def test_origin_advance_between_host_applies_keeps_the_signed_batch(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log)
        ctx.checkout_diagnostic = lambda *_: (
            "origin/main advanced to bbbbbbbbbbbb" if "apply server" in log else None
        )

        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertEqual(log.count("sign"), 1)
        self.assertLess(log.index("apply server"), log.index("apply client"))
        self.assertNotIn("cancel server", log)

    def test_mixed_deferred_fleet_falls_back_to_post_build_signing(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log, deferred_hosts={"server"})
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertLess(log.index("batch_build server,client"), log.index("sign"))

    def test_remote_signature_defaults_to_legacy_plan_unless_opted_in(self) -> None:
        sig = "-----BEGIN SSH SIGNATURE-----\nREMOTE\n-----END SSH SIGNATURE-----\n"
        for opt_in in (False, True):
            log: list[str] = []
            plan_r, plan_w = os.pipe()
            sig_r, sig_w = os.pipe()
            try:
                ctx = self._make_ctx(
                    log,
                    remote_signature=True,
                    deferred_hosts={"server", "client"},
                    remote_signer_supports_deferred=opt_in,
                )
                ctx.remote_plan_fd = plan_w
                ctx.remote_sig_fd = sig_r
                os.write(sig_w, (json.dumps(sig) + "\n").encode("utf-8"))
                os.close(sig_w)
                sig_w = -1
                self.assertEqual(operator_plan.operator_update(ctx), 0)
                os.close(plan_w)
                plan_w = -1
                sent_plan = json.loads(os.read(plan_r, 65536).decode("utf-8"))
                if opt_in:
                    self.assertEqual(
                        sent_plan["expires"] - sent_plan["issued"],
                        operator_plan.DEFERRED_PLAN_TTL_SECONDS,
                    )
                    self.assertIn("attestor", sent_plan)
                    self.assertEqual(
                        sent_plan["targets"][0]["closure"],
                        str(self.closures["server"]),
                    )
                    self.assertIsNone(sent_plan["targets"][0]["digest"])
                    self.assertLess(log.index("verify server"), log.index("batch_build server,client"))
                else:
                    self.assertEqual(
                        sent_plan["expires"] - sent_plan["issued"],
                        operator_plan.PLAN_TTL_SECONDS,
                    )
                    self.assertNotIn("attestor", sent_plan)
                    self.assertEqual(sent_plan["targets"][0]["closure"], str(self.closures["server"]))
                    self.assertEqual(sent_plan["targets"][0]["digest"], "0" * 64)
                    self.assertLess(log.index("batch_build server,client"), log.index("verify server"))
            finally:
                for fd in (plan_r, plan_w, sig_r, sig_w):
                    if fd >= 0:
                        os.close(fd)

    def test_up_to_date_fleet_never_selects_key(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log, os_needed={"server": False, "client": False})
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertEqual(log, ["status server", "status client"])

    def test_enrollment_change_fails_closed_with_migration_guidance(self) -> None:
        old_h = "/nix/store/11111111111111111111111111111111-svc"
        new_h = "/nix/store/22222222222222222222222222222222-svc"
        self._write_policy(
            self.closures["server"],
            {
                "revision": self.revision,
                "name": "server",
                "fleet": "example/fleet",
                "mode": "switch",
                "enrollment": "b" * 64,
                "serviceHandler": new_h,
                "datasets": {},
            },
        )
        log: list[str] = []
        ctx = self._make_ctx(log, installed_policies={"server": {"serviceHandler": old_h}})
        with self.assertRaises(operator_plan.EnrollmentMismatchError) as exc:
            operator_plan.operator_update(ctx)
        msg = str(exc.exception)
        self.assertIn("ks: fleet enrollment changed on: server", msg)
        self.assertIn(f"serviceHandler changed ({old_h} -> {new_h})", msg)
        self.assertIn("ks update --sudo --os-only server", msg)
        self.assertNotIn("select_key", log)
        self.assertNotIn("sign", log)
        self.assertNotIn("copy server offline=False", log)

    def test_missing_candidate_enrollment_fails_closed(self) -> None:
        self._write_policy(
            self.closures["server"],
            {
                "revision": self.revision,
                "name": "server",
                "fleet": "example/fleet",
                "mode": "switch",
                "datasets": {},
            },
        )
        log: list[str] = []
        ctx = self._make_ctx(log)
        with self.assertRaises(operator_plan.EnrollmentMismatchError) as exc:
            operator_plan.operator_update(ctx)
        self.assertIn("ks update --sudo --os-only server", str(exc.exception))
        self.assertNotIn("select_key", log)

    def test_service_host_ordered_last_and_service_only_skips_builds(self) -> None:
        # Combined OS + services: server (service_host) is ordered after client.
        log: list[str] = []
        ctx = self._make_ctx(
            log,
            hosts=("server", "client"),
            os_needed={"server": True, "client": True},
            svc_components={"server": ("core", "development")},
            service_host="server",
        )
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertLess(log.index("apply client"), log.index("apply server"))
        self.assertIn("applied server os=True svc=core,development", log)

        # Service-only: zero builds, zero copies, receipt verified.
        svc_log: list[str] = []
        svc_ctx = self._make_ctx(
            svc_log,
            hosts=("server",),
            os_needed={"server": False},
            svc_components={"server": ("core",)},
            service_host="server",
        )
        self.assertEqual(operator_plan.operator_update(svc_ctx), 0)
        self.assertFalse(any(e.startswith(("build", "batch_build", "copy")) for e in svc_log))
        self.assertIn("applied server os=False svc=core", svc_log)

        # Bad services receipt fails closed before on_applied.
        bad_log: list[str] = []
        bad_ctx = self._make_ctx(
            bad_log,
            hosts=("server",),
            os_needed={"server": False},
            svc_components={"server": ("core",)},
            service_host="server",
            bad_service_receipt=True,
        )
        with self.assertRaises(operator_plan.OperatorPlanError):
            operator_plan.operator_update(bad_ctx)
        self.assertFalse(any(e.startswith("applied ") for e in bad_log))

    def test_prepare_only_and_offline_and_fail_before_apply(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log, prepare_only=True)
        self.assertEqual(operator_plan.operator_update(ctx), 0)
        self.assertNotIn("select_key", log)
        self.assertNotIn("sign", log)

        off_log: list[str] = []
        off_ctx = self._make_ctx(off_log, offline=True)
        self.assertEqual(operator_plan.operator_update(off_ctx), 0)
        self.assertIn("copy server offline=True", off_log)
        self.assertFalse(any(e.startswith("batch_build") for e in off_log))

        for fail_on in ("status client", "prepare client", "verify client"):
            with self.subTest(fail_on=fail_on):
                f_log: list[str] = []
                f_ctx = self._make_ctx(f_log, fail_on=fail_on)
                with self.assertRaises(operator_plan.OperatorPlanError):
                    operator_plan.operator_update(f_ctx)
                self.assertFalse(any(e.startswith("apply ") for e in f_log))

        partial_log: list[str] = []
        partial_ctx = self._make_ctx(partial_log, fail_on="apply client")
        with self.assertRaises(operator_plan.OperatorPlanError):
            operator_plan.operator_update(partial_ctx)
        self.assertIn("applied server os=True svc=", partial_log)
        self.assertNotIn("applied client os=True svc=", partial_log)

    def test_concurrent_flock_blocks_before_status(self) -> None:
        log: list[str] = []
        ctx = self._make_ctx(log)
        fd = os.open(str(self.repo), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(operator_plan.OperatorPlanError):
                operator_plan.operator_update(ctx)
            self.assertEqual(log, [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_remote_signature_transport_valid_and_invalid(self) -> None:
        plan_r, plan_w = os.pipe()
        sig_r, sig_w = os.pipe()

        def signer() -> None:
            with os.fdopen(plan_r, "rb") as f:
                raw = f.readline()
            self.assertTrue(raw.endswith(b"\n"))
            os.write(sig_w, (json.dumps("-----BEGIN SSH SIGNATURE-----ok") + "\n").encode("utf-8"))
            os.close(sig_w)

        t = threading.Thread(target=signer, daemon=True)
        t.start()
        log: list[str] = []
        ctx = self._make_ctx(log, check_auth=True, remote_signature=True)
        ctx.remote_plan_fd = plan_w
        ctx.remote_sig_fd = sig_r
        try:
            self.assertEqual(operator_plan.operator_update(ctx), 0)
            self.assertNotIn("select_key", log)
            self.assertIn("check server", log)
            self.assertIn("check client", log)
        finally:
            os.close(plan_w)
            os.close(sig_r)
            t.join(timeout=2)

        for bad in (b"", b'{"message":"sub","signature":"x"}\n', b'"not-an-ssh-sig"\n'):
            with self.subTest(bad=bad):
                p_r, p_w = os.pipe()
                s_r, s_w = os.pipe()
                os.write(s_w, bad)
                os.close(s_w)
                bad_log: list[str] = []
                bad_ctx = self._make_ctx(bad_log, check_auth=True, remote_signature=True)
                bad_ctx.remote_plan_fd = p_w
                bad_ctx.remote_sig_fd = s_r
                try:
                    with self.assertRaises(operator_plan.OperatorPlanError):
                        operator_plan.operator_update(bad_ctx)
                    self.assertFalse(
                        any(e.startswith(("check ", "verify ", "apply ")) for e in bad_log)
                    )
                finally:
                    os.close(p_r)
                    os.close(p_w)
                    os.close(s_r)


class KsSudoSessionTests(unittest.TestCase):
    def test_zombie_session_is_rejected_without_hanging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "host"
            d.mkdir()
            os.mkfifo(d / "in")
            os.mkfifo(d / "out")
            (d / "ready").touch()
            pid = os.fork()
            if pid == 0:
                os._exit(0)
            try:
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                (d / "pid").write_text(f"{pid}\n", encoding="utf-8")
                old = os.environ.get("KS_SUDO_DIR")
                os.environ["KS_SUDO_DIR"] = td
                try:
                    mgr = sudo_session.SudoSessionManager()
                    self.assertFalse(mgr.has("host"))
                    rc, out = mgr.run("host", "true")
                    self.assertEqual(rc, 125)
                    self.assertEqual(out, "")
                finally:
                    if old is None:
                        os.environ.pop("KS_SUDO_DIR", None)
                    else:
                        os.environ["KS_SUDO_DIR"] = old
            finally:
                os.waitpid(pid, 0)


class KsSecretsCliTests(unittest.TestCase):
    def test_default_status_runs_without_flake(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch("shutil.which", return_value=None):
            rc = secrets.cmd_secrets([], lambda: (_ for _ in ()).throw(SystemExit(1)))
        self.assertEqual(rc, 0)
        self.assertIn("=== Host:", buf.getvalue())
        self.assertIn("--- TPM2 & Secure Boot ---", buf.getvalue())

    def test_consumer_integration_dispatch_and_help_without_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flake = Path(td)
            integ_dir = flake / "lib/ks_secrets"
            integ_dir.mkdir(parents=True)
            (integ_dir / "integration.py").write_text(
                "KS_SECRETS_API = 1\n"
                "class Demo:\n"
                "    openbao_url = 'https://openbao.example.com'\n"
                "    def subcommands(self):\n"
                "        return {'reconfigure': 're-apply OpenBao policies'}\n"
                "    def dispatch(self, sub, args, *, flake, openbao_url):\n"
                "        print(f'{sub}|{list(args)}|{flake}|{openbao_url}')\n"
                "        return 0\n"
                "def get_integration():\n"
                "    return Demo()\n",
                encoding="utf-8",
            )
            help_buf = io.StringIO()
            with patch("sys.stdout", help_buf):
                rc_help = secrets.cmd_secrets(["--help"], lambda: flake)
            self.assertEqual(rc_help, 0)
            self.assertIn("reconfigure", help_buf.getvalue())
            self.assertFalse((integ_dir / "__pycache__").exists())

            out_buf = io.StringIO()
            with patch("sys.stdout", out_buf):
                rc = secrets.cmd_secrets(["reconfigure", "--generate-root"], lambda: flake)
            self.assertEqual(rc, 0)
            self.assertIn(
                f"reconfigure|['--generate-root']|{flake}|https://openbao.example.com",
                out_buf.getvalue(),
            )

    def test_unknown_command_returns_2(self) -> None:
        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            rc = secrets.cmd_secrets(["nonexistent"], lambda: (_ for _ in ()).throw(SystemExit(1)))
        self.assertEqual(rc, 2)
        self.assertIn("unknown command: nonexistent", err_buf.getvalue())

    def test_enroll_tpm_dry_run_reads_meta_and_rejects_nonroot_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "tpm-secrets.json"
            meta.write_text(
                json.dumps(
                    {
                        "pcrProfile": "stringent",
                        "primaryDevice": "/dev/zvol/rpool/credstore",
                        "luksPcrs": "0+1+2+7",
                        "stage2Pcrs": "0+1+2+7+15",
                        "requireTpmPin": True,
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with patch("sys.stdout", buf), patch("shutil.which", return_value=None):
                rc = secrets.secrets_enroll_tpm([], geteuid=lambda: 1000, tpm_meta_path=meta)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("profile=stringent, mode=DRY-RUN", out)
            self.assertIn("--tpm2-pcrs=0+1+2+7 --tpm2-with-pin=yes", out)

            with self.assertRaises(SystemExit) as ctx:
                secrets.secrets_enroll_tpm(["--apply"], geteuid=lambda: 1000, tpm_meta_path=meta)
            self.assertEqual(ctx.exception.code, 1)

    def test_seal_share_dry_run_and_nonroot_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "tpm-secrets.json"
            meta.write_text(
                json.dumps(
                    {
                        "stage2Pcrs": "0+1+2+7+15",
                        "openbaoUnseal": {"credentialPath": "/etc/credstore.encrypted/custom.cred"},
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = secrets.secrets_seal_share([], geteuid=lambda: 1000, tpm_meta_path=meta)
            self.assertEqual(rc, 0)
            self.assertIn("Stage-2 PCRs:    0+1+2+7+15", buf.getvalue())
            self.assertIn("Credential path: /etc/credstore.encrypted/custom.cred", buf.getvalue())

            with self.assertRaises(SystemExit) as ctx:
                secrets.secrets_seal_share(["--apply"], geteuid=lambda: 1000, tpm_meta_path=meta)
            self.assertEqual(ctx.exception.code, 1)

    def test_seal_share_apply_embeds_stem_name_in_primary_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cred_path = root / "openbao-share.cred"
            meta = root / "tpm-secrets.json"
            meta.write_text(
                json.dumps(
                    {
                        "stage2Pcrs": "7+15",
                        "openbaoUnseal": {"credentialPath": str(cred_path)},
                    }
                ),
                encoding="utf-8",
            )

            # Primary path: keystone-seal-credential receives stem "openbao-share".
            primary_calls: list[list[str]] = []

            def fake_primary(cmd: list[str], **kwargs: Any) -> Any:
                primary_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                patch("shutil.which", return_value="/run/current-system/sw/bin/keystone-seal-credential"),
                patch("sys.stdin", io.StringIO("synthetic-share-value\n")),
                patch("subprocess.run", side_effect=fake_primary),
            ):
                rc = secrets.secrets_seal_share(["--apply"], geteuid=lambda: 0, tpm_meta_path=meta)
            self.assertEqual(rc, 0)
            seal_cmds = [c for c in primary_calls if c[0] == "keystone-seal-credential"]
            self.assertEqual(len(seal_cmds), 1)
            self.assertEqual(seal_cmds[0][1], "openbao-share")

            # Fallback path: systemd-creds encrypt MUST also embed --name=openbao-share.
            fallback_calls: list[list[str]] = []

            def fake_fallback(cmd: list[str], **kwargs: Any) -> Any:
                fallback_calls.append(cmd)
                if cmd[0] == "systemd-creds":
                    cred_path.write_bytes(b"sealed")
                return subprocess.CompletedProcess(cmd, 0)

            with (
                patch("shutil.which", return_value=None),
                patch("sys.stdin", io.StringIO("synthetic-share-value\n")),
                patch("subprocess.run", side_effect=fake_fallback),
            ):
                rc = secrets.secrets_seal_share(["--apply"], geteuid=lambda: 0, tpm_meta_path=meta)
            self.assertEqual(rc, 0)
            creds_cmds = [c for c in fallback_calls if c[0] == "systemd-creds"]
            self.assertEqual(len(creds_cmds), 1)
            self.assertIn("--name=openbao-share", creds_cmds[0])

    def test_edit_creates_missing_file_with_yubikey_recipients(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flake = Path(td)
            (flake / "secrets").mkdir()
            (flake / "secrets/recipients.nix").write_text(
                '{ admins = { yk1 = "age1yubikey1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"; }; }\n',
                encoding="utf-8",
            )
            calls: list[list[str]] = []

            def fake_run(cmd: list[str], **kwargs: Any) -> Any:
                if cmd[0] == "sops":
                    calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=fake_run):
                rc = secrets.secrets_edit([], flake)
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "sops")
            self.assertEqual(calls[0][1], "--age")
            self.assertIn("age1yubikey1", calls[0][2])
            self.assertTrue(calls[0][3].endswith("secrets/bootstrap.yaml"))


class HeartbeatAndQuietTests(unittest.TestCase):
    def test_parse_probe_filters_bogus_temps_and_marks_vps_na(self) -> None:
        from ks_cli import heartbeat

        raw_workstation = "\n".join(
            [
                "CUR=/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-nixos-system-ncrmro-workstation-26.11",
                "STG=/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-nixos-system-ncrmro-workstation-26.11",
                "STG_LINK=system-103-link",
                'POLICY_CUR={"revision":"1111111111111111111111111111111111111111"}',
                'POLICY_STG={"revision":"9470e634796c979a0a89eb2fd9b772177b3fcf59"}',
                "SVC_ACTIVE=79",
                "HWMON=gigabyte_wmi|temp2_input|-55000",
                "HWMON=k10temp|Tctl|91250",
                "HWMON=nvme|Composite|51850",
                'SMART=smartctl_device_temperature_celsius{device="nvme0",protocol="nvme"} 51',
                'SMART=smartctl_device_temperature_celsius{device="nvme1",protocol="nvme"} 52',
                "SMART=smartctl_scrape_timestamp_seconds 1700000000",
            ]
        )
        ws = heartbeat.parse_probe_output(
            raw_workstation,
            host="ncrmro-workstation",
            region="office",
            mode="boot",
            now_ts=1700000100,
        )
        self.assertEqual(ws.region, "office")
        self.assertEqual(ws.cpu_temp_c, 91.2)
        self.assertEqual(ws.disk_max_temp_c, 52.0)
        self.assertFalse(ws.disk_stale)
        self.assertEqual(ws.staged_generation, 103)
        self.assertEqual(ws.services_active, 79)
        self.assertEqual(ws.services_failed, 0)

        # Stale SMART timestamp must set disk_stale=True.
        ws_stale = heartbeat.parse_probe_output(
            raw_workstation,
            host="ncrmro-workstation",
            region="office",
            mode="boot",
            now_ts=1700010000,
        )
        self.assertTrue(ws_stale.disk_stale)

        # Sensorless VPS (mercury) must report None (rendered as N/A), never fake 0.
        raw_vps = "\n".join(
            [
                "CUR=/nix/store/cccccccccccccccccccccccccccccccc-nixos-system-mercury-26.11",
                "STG=/nix/store/cccccccccccccccccccccccccccccccc-nixos-system-mercury-26.11",
                "SVC_ACTIVE=53",
            ]
        )
        vps = heartbeat.parse_probe_output(raw_vps, host="mercury", region="fleet", mode="switch")
        self.assertIsNone(vps.cpu_temp_c)
        self.assertIsNone(vps.disk_max_temp_c)
        self.assertEqual(vps.services_active, 53)
        self.assertEqual(vps.services_failed, 0)

    def test_render_heartbeat_delta_groups_by_region_and_highlights_service_changes(self) -> None:
        from ks_cli import heartbeat

        before = {
            "ocean": heartbeat.HostHeartbeat(
                host="ocean",
                region="home",
                mode="switch",
                current_system="/nix/store/" + "1" * 32 + "-nixos-system-ocean-26.11",
                staged_system="/nix/store/" + "1" * 32 + "-nixos-system-ocean-26.11",
                current_revision="aaaaaaa000000000000000000000000000000000",
                cpu_temp_c=68.0,
                disk_max_temp_c=57.0,
                services_active=81,
                services_failed=1,
                failed_units=("old-broken.service",),
            ),
            "ncrmro-laptop": heartbeat.HostHeartbeat(
                host="ncrmro-laptop",
                region="office",
                mode="boot",
                current_system="/nix/store/" + "2" * 32 + "-nixos-system-ncrmro-laptop-26.11",
                staged_system="/nix/store/" + "2" * 32 + "-nixos-system-ncrmro-laptop-26.11",
                staged_generation=66,
                cpu_temp_c=84.8,
                disk_max_temp_c=40.0,
                services_active=79,
                services_failed=0,
                failed_units=(),
            ),
            "mercury": heartbeat.HostHeartbeat(
                host="mercury",
                region="fleet",
                mode="switch",
                current_system="/nix/store/" + "3" * 32 + "-nixos-system-mercury-26.11",
                staged_system="/nix/store/" + "3" * 32 + "-nixos-system-mercury-26.11",
                current_revision="aaaaaaa000000000000000000000000000000000",
                cpu_temp_c=None,
                disk_max_temp_c=None,
                services_active=53,
                services_failed=0,
            ),
        }
        after = {
            "ocean": heartbeat.HostHeartbeat(
                host="ocean",
                region="home",
                mode="switch",
                current_system="/nix/store/" + "4" * 32 + "-nixos-system-ocean-26.11",
                staged_system="/nix/store/" + "4" * 32 + "-nixos-system-ocean-26.11",
                current_revision="9470e63400000000000000000000000000000000",
                cpu_temp_c=66.0,
                disk_max_temp_c=56.0,
                services_active=82,
                services_failed=0,
                failed_units=(),
            ),
            "ncrmro-laptop": heartbeat.HostHeartbeat(
                host="ncrmro-laptop",
                region="office",
                mode="boot",
                current_system="/nix/store/" + "2" * 32 + "-nixos-system-ncrmro-laptop-26.11",
                staged_system="/nix/store/" + "5" * 32 + "-nixos-system-ncrmro-laptop-26.11",
                staged_generation=67,
                cpu_temp_c=72.0,
                disk_max_temp_c=40.0,
                services_active=78,
                services_failed=1,
                failed_units=("automatic-timezoned.service",),
            ),
            "mercury": heartbeat.HostHeartbeat(
                host="mercury",
                region="fleet",
                mode="switch",
                current_system="/nix/store/" + "3" * 32 + "-nixos-system-mercury-26.11",
                staged_system="/nix/store/" + "3" * 32 + "-nixos-system-mercury-26.11",
                current_revision="aaaaaaa000000000000000000000000000000000",
                cpu_temp_c=None,
                disk_max_temp_c=None,
                services_active=53,
                services_failed=0,
            ),
        }
        table = heartbeat.render_heartbeat_delta(before, after, host_order=["mercury", "ncrmro-laptop", "ocean"])
        self.assertLess(table.index("Region: home"), table.index("Region: office"))
        self.assertLess(table.index("Region: office"), table.index("Region: fleet"))
        self.assertIn("N/A → N/A", table)
        self.assertIn("[-recovered: old-broken.service]", table)
        self.assertIn("[+failed: automatic-timezoned.service]", table)
        self.assertIn("gen 66 → gen 67*", table)
        self.assertIn("Totals: 3 hosts · active 213 → 213 · failed 1 → 1 (new: 1, recovered: 1)", table)

        # Unreachable after must not emit false -recovered; unreachable before must not emit false +failed.
        unreach_before = {
            "ocean": before["ocean"],
            "mercury": heartbeat.HostHeartbeat(host="mercury", region="fleet", mode="switch", reachable=False),
        }
        unreach_after = {
            "ocean": heartbeat.HostHeartbeat(host="ocean", region="home", mode="switch", reachable=False),
            "mercury": heartbeat.HostHeartbeat(
                host="mercury",
                region="fleet",
                mode="switch",
                reachable=True,
                services_active=50,
                services_failed=1,
                failed_units=("preexisting.service",),
            ),
        }
        unreach_table = heartbeat.render_heartbeat_delta(unreach_before, unreach_after)
        self.assertNotIn("-recovered:", unreach_table)
        self.assertNotIn("+failed:", unreach_table)
        self.assertIn("[failed: preexisting.service]", unreach_table)
        self.assertIn("(new: 0, recovered: 0)", unreach_table)

    def test_signed_plan_ssh_opts_allow_ssh_certs_without_raw_sk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = update.parse_args(["--flake", td, "--signed-plan", "ocean"], explicit_flake=None)
            runner = update.UpdateRunner(cfg, local_host="ncrmro-workstation")
            runner._inventory = {
                "ocean": {
                    "hostname": "ocean",
                    "sshTarget": "ocean.mercury",
                    "hostPublicKey": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST",
                    "region": "home",
                }
            }
            try:
                _target, ssh_opts = runner._ssh_setup("ocean")
                alg_opt = next(o for o in ssh_opts if o.startswith("PubkeyAcceptedAlgorithms="))
                self.assertIn("ssh-ed25519-cert-v01@openssh.com", alg_opt)
                self.assertIn("ecdsa-sha2-nistp256-cert-v01@openssh.com", alg_opt)
                self.assertNotIn("sk-ssh-ed25519@openssh.com", alg_opt)
            finally:
                runner.cleanup()

    def test_parallel_operator_phases_and_timing_footer(self) -> None:
        import io
        import time

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            hosts = ("h1", "h2", "h3", "h4")
            closures = {}
            for h in hosts:
                cdir = repo / f"closure-{h}"
                (cdir / "etc/keystone").mkdir(parents=True)
                (cdir / "etc/keystone/operator-fleet.json").write_text(
                    json.dumps(
                        {
                            "revision": "rev1",
                            "fleet": "test/fleet",
                            "name": h,
                            "mode": "switch",
                            "enrollment": "a" * 64,
                            "datasets": {},
                        }
                    ),
                    encoding="utf-8",
                )
                closures[h] = str(cdir)

            def fake_req(h: str, req: dict) -> dict:
                op = req["op"]
                if op in ("status", "prepare", "verify"):
                    time.sleep(0.05)
                if op == "status":
                    return {
                        "protocol": operator_plan.PROTOCOL_OS,
                        "fleet": "test/fleet",
                        "name": h,
                        "mode": "switch",
                        "current": "/nix/store/old",
                        "staged": "/nix/store/old",
                        "enrollment": "a" * 64,
                        "datasets": {},
                    }
                if op == "prepare":
                    return {
                        "protocol": operator_plan.PROTOCOL_OS,
                        "fleet": "test/fleet",
                        "name": h,
                        "mode": "switch",
                        "current": "/nix/store/old",
                        "staged": "/nix/store/old",
                        "enrollment": "a" * 64,
                        "datasets": {},
                        "nonce": f"n-{h}",
                    }
                if op == "verify":
                    return {"verified": h}
                if op == "apply":
                    return {
                        "applied": h,
                        "mode": "switch",
                        "current": closures[h],
                        "staged": closures[h],
                    }
                raise AssertionError(f"unexpected op {op}")

            def fake_copy(h: str, path: str, offline: bool) -> None:
                time.sleep(0.08)

            timings: dict[str, float] = {}
            stderr = io.StringIO()
            ctx = operator_plan.OperatorContext(
                repo_root=repo,
                fleet="test/fleet",
                revision="rev1",
                local_host="local-box",
                hosts=hosts,
                targets={h: operator_plan.HostTarget(mode="switch") for h in hosts},
                operator_request=fake_req,
                select_operator_key=lambda: "/tmp/key_sk",
                sign_plan=lambda _id, _plan: {"signature": "sig", "message": "{}"},
                digest_closure=lambda _p: "b" * 64,
                build_host=lambda h: closures[h],
                copy_closure=fake_copy,
                clean_head=lambda _r, _rev, _off: True,
                stderr=stderr,
                phase_timings=timings,
            )
            t0 = time.monotonic()
            rc = operator_plan.operator_update(ctx)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            # Serial would be 4*(0.05*3 + 0.08) = 0.92s; parallel should stay well below 0.65s.
            self.assertLess(elapsed, 0.65, f"expected parallel execution, took {elapsed:.3f}s")
            self.assertIn("total", timings)
            self.assertIn("ks: timing —", stderr.getvalue())

    def test_yubikey_sign_retry_recovers_without_reprepare(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            cdir = repo / "closure-h1"
            (cdir / "etc/keystone").mkdir(parents=True)
            (cdir / "etc/keystone/operator-fleet.json").write_text(
                json.dumps(
                    {
                        "revision": "rev1",
                        "fleet": "test/fleet",
                        "name": "h1",
                        "mode": "switch",
                        "enrollment": "a" * 64,
                        "datasets": {},
                    }
                ),
                encoding="utf-8",
            )
            prep_calls = 0
            sign_calls = 0

            def fake_req(h: str, req: dict) -> dict:
                nonlocal prep_calls
                op = req["op"]
                if op == "status":
                    return {
                        "protocol": operator_plan.PROTOCOL_OS,
                        "fleet": "test/fleet",
                        "name": h,
                        "mode": "switch",
                        "current": "/nix/store/old",
                        "staged": "/nix/store/old",
                        "enrollment": "a" * 64,
                        "datasets": {},
                    }
                if op == "prepare":
                    prep_calls += 1
                    return {
                        "protocol": operator_plan.PROTOCOL_OS,
                        "fleet": "test/fleet",
                        "name": h,
                        "mode": "switch",
                        "current": "/nix/store/old",
                        "staged": "/nix/store/old",
                        "enrollment": "a" * 64,
                        "datasets": {},
                        "nonce": "n-h1",
                    }
                if op == "verify":
                    return {"verified": h}
                if op == "apply":
                    return {"applied": h, "mode": "switch", "current": str(cdir), "staged": str(cdir)}
                raise AssertionError(op)

            def flaky_sign(_id: str, _plan: dict) -> dict:
                nonlocal sign_calls
                sign_calls += 1
                if sign_calls < 3:
                    raise operator_plan.OperatorPlanError("ks: signing failed or cancelled")
                return {"signature": "sig", "message": "{}"}

            retries_prompted: list[str] = []
            ctx = operator_plan.OperatorContext(
                repo_root=repo,
                fleet="test/fleet",
                revision="rev1",
                local_host="h1",
                hosts=("h1",),
                targets={"h1": operator_plan.HostTarget(mode="switch")},
                operator_request=fake_req,
                select_operator_key=lambda: "/tmp/key_sk",
                sign_plan=flaky_sign,
                digest_closure=lambda _p: "b" * 64,
                build_host=lambda _h: str(cdir),
                copy_closure=lambda _h, _p, _o: None,
                clean_head=lambda _r, _rev, _off: True,
                stderr=io.StringIO(),
                confirm_retry=lambda msg: (retries_prompted.append(msg) or True),
            )
            self.assertEqual(operator_plan.operator_update(ctx), 0)
            self.assertEqual(sign_calls, 3)
            self.assertEqual(prep_calls, 1)
            self.assertEqual(len(retries_prompted), 2)

            # Declining retry fails closed immediately on first error.
            sign_calls = 0
            ctx_decline = operator_plan.OperatorContext(
                repo_root=repo,
                fleet="test/fleet",
                revision="rev1",
                local_host="h1",
                hosts=("h1",),
                targets={"h1": operator_plan.HostTarget(mode="switch")},
                operator_request=fake_req,
                select_operator_key=lambda: "/tmp/key_sk",
                sign_plan=flaky_sign,
                digest_closure=lambda _p: "b" * 64,
                build_host=lambda _h: str(cdir),
                copy_closure=lambda _h, _p, _o: None,
                clean_head=lambda _r, _rev, _off: True,
                stderr=io.StringIO(),
                confirm_retry=lambda _msg: False,
            )
            with self.assertRaises(operator_plan.OperatorPlanError):
                operator_plan.operator_update(ctx_decline)
            self.assertEqual(sign_calls, 1)

    def test_build_only_mode_skips_local_and_remote_sudo_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "flake.nix").write_text("{}\n")
            cfg = update.parse_args(["--flake", td, "--build", "--dev", "remote-a", "local-a"])
            runner = update.UpdateRunner(cfg, local_host="local-a")
            runner.hosts = ["remote-a", "local-a"]
            runner.modes = {"remote-a": "build", "local-a": "build"}
            runner.plans = {
                "remote-a": update.HostPlan(os_needed=True, os_reason="changed"),
                "local-a": update.HostPlan(os_needed=True, os_reason="changed"),
            }
            called: list[str] = []
            runner.sudo.open = lambda *a, **kw: (called.append("open") or 0)  # type: ignore[method-assign]
            runner.sudo.hold_local = lambda *a, **kw: (called.append("hold_local") or 0)  # type: ignore[method-assign]
            runner._acquire_sudo()
            self.assertEqual(called, [])

            # Per-host build mode is also skipped when global cfg.mode is switch.
            cfg_mixed = update.parse_args(["--flake", td, "--sudo", "remote-a"])
            runner_mixed = update.UpdateRunner(cfg_mixed, local_host="local-a")
            runner_mixed.hosts = ["remote-a"]
            runner_mixed.modes = {"remote-a": "build"}
            runner_mixed.plans = {
                "remote-a": update.HostPlan(os_needed=True, os_reason="changed"),
            }
            runner_mixed.sudo.open = lambda *a, **kw: (called.append("open") or 0)  # type: ignore[method-assign]
            runner_mixed.sudo.hold_local = lambda *a, **kw: (called.append("hold_local") or 0)  # type: ignore[method-assign]
            runner_mixed._acquire_sudo()
            self.assertEqual(called, [])

    def test_consumer_hook_serializes_concurrent_walk_away_hooks(self) -> None:
        import concurrent.futures
        import time

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "flake.nix").write_text("{}\n")
            cfg = update.parse_args(["--flake", td, "--dev", "local-a"])
            runner = update.UpdateRunner(cfg, local_host="local-a")
            runner._walk_away = True

            orig_stdin = sys.stdin
            orig_walk_away = os.environ.get("KS_UPDATE_WALK_AWAY")
            orig_git_prompt = os.environ.get("GIT_TERMINAL_PROMPT")
            active = 0
            max_active = 0
            observed: list[tuple[str, str | None, str | None, bool]] = []

            def fake_hook(host: str) -> str:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                try:
                    time.sleep(0.02)
                    observed.append(
                        (
                            host,
                            os.environ.get("KS_UPDATE_WALK_AWAY"),
                            os.environ.get("GIT_TERMINAL_PROMPT"),
                            sys.stdin.closed,
                        )
                    )
                    self.assertEqual(sys.stdin.read(), "")
                    return host
                finally:
                    active -= 1

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(
                    pool.map(
                        lambda h: runner._consumer_hook(fake_hook, h),
                        ["h1", "h2", "h3", "h4"],
                    )
                )

            self.assertEqual(results, ["h1", "h2", "h3", "h4"])
            self.assertEqual(max_active, 1)
            self.assertEqual(len(observed), 4)
            for _host, walk_away, git_prompt, closed in observed:
                self.assertEqual(walk_away, "1")
                self.assertEqual(git_prompt, "0")
                self.assertFalse(closed)
            self.assertIs(sys.stdin, orig_stdin)
            self.assertEqual(os.environ.get("KS_UPDATE_WALK_AWAY"), orig_walk_away)
            self.assertEqual(os.environ.get("GIT_TERMINAL_PROMPT"), orig_git_prompt)


if __name__ == "__main__":
    unittest.main()
