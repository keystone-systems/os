"""Unit tests for FlowTracker measurement and read-only `--dry-run` failure detection."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ks_cli import flow_metrics, preflight, signed_cache, update


class FlowTrackerTests(unittest.TestCase):
    def test_spans_milestones_and_waterfall_summary(self) -> None:
        now = [100.0]

        def clock() -> float:
            return now[0]

        tracker = flow_metrics.FlowTracker(clock=clock)
        with tracker.span("resolve"):
            now[0] += 0.05
        with tracker.span("plan"):
            now[0] += 0.20
        tracker.mark_milestone("approvalReady")
        tracker.mark_milestone("authHandoff")
        now[0] += 1.50
        tracker.mark_milestone("signed")
        now[0] += 0.10
        tracker.mark_milestone("approvalVerified")

        with self.assertRaises(RuntimeError):
            with tracker.span("apply"):
                now[0] += 0.05
                raise RuntimeError("boom on host")

        tracker.add_diagnostic(
            "PENDING_GENERATION",
            "error",
            "staged differs from current",
            host="ocean",
            remediation="Reboot ocean",
        )

        report = tracker.to_report(
            ok=False,
            dry_run=True,
            fleet="example/fleet",
            revision="a" * 40,
            signed_plan=True,
            deferred_eligible=True,
            hosts={"ocean": {"mode": "switch"}},
            phases_ms={"planMs": 200},
        )
        self.assertEqual(report["schemaVersion"], 2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"], {"errors": 1, "warnings": 0, "info": 0})
        self.assertEqual([s["name"] for s in report["spans"]], ["resolve", "plan", "apply"])
        self.assertEqual(report["spans"][2]["status"], "error")
        self.assertEqual(report["spans"][2]["detail"], "boom on host")
        self.assertEqual(report["phasesMs"]["authHandoffMs"], 250)
        self.assertEqual(report["phasesMs"]["approvalSignMs"], 1500)
        self.assertEqual(report["phasesMs"]["approvalVerifiedMs"], 1850)

        rendered = flow_metrics.render_flow_summary(tracker)
        self.assertIn("ERROR [PENDING_GENERATION] (ocean)", rendered)
        self.assertIn("fix: Reboot ocean", rendered)
        self.assertIn("auth_handoff 250ms", rendered)
        self.assertIn("apply/error 50ms", rendered)


class DryRunPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ks-dryrun-test-"))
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
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-qm",
                "baseline",
            ],
            check=True,
        )
        self.rev = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(
            ["git", "-C", str(self.repo), "update-ref", "refs/remotes/origin/main", self.rev],
            check=True,
        )
        self.client = self.tmp / "ks-operator-fleet"
        self.client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.client.chmod(0o755)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plan(self, *, os_needed: bool = True, svc: tuple[str, ...] = ()) -> update.HostPlan:
        return update.HostPlan(os_needed=os_needed, os_reason="default", svc_components=svc)

    def _valid_status(self, host: str, *, deferred: bool = True, current: str = "cur", staged: str = "cur") -> dict[str, object]:
        return {
            "name": host,
            "mode": "switch",
            "enrollment": "a" * 64,
            "datasets": {},
            "current": current,
            "staged": staged,
            "booted": current,
            "fleet": "example/fleet",
            "protocol": "keystone-operator-os-v1",
            "updates": "keystone-operator-update-v2",
            "services": True,
            "deferred": deferred,
        }

    def test_clean_fleet_dry_run_passes_without_calling_prepare(self) -> None:
        ops_called: list[str] = []
        tracker = flow_metrics.FlowTracker()

        def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
            op = str(payload["op"])
            ops_called.append(f"{op}:{h}")
            self.assertEqual(op, "status", "dry-run must NEVER call prepare/verify/apply")
            return self._valid_status(h, deferred=True)

        details, deferred = preflight.run_signed_dry_run_preflight(
            repo_root=self.repo,
            fleet="example/fleet",
            revision=self.rev,
            hosts=("ocean", "laptop"),
            modes={"ocean": "switch", "laptop": "switch"},
            plans={"ocean": self._plan(), "laptop": self._plan()},
            operator_client=str(self.client),
            offline=True,
            remote_signature=False,
            local_build=True,
            service_host="ocean",
            operator_request=op_req,
            select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_green",
            probe_signed_cache=None,
            tracker=tracker,
        )
        self.assertEqual(tracker.error_count, 0)
        self.assertFalse(deferred, "offline runs are never deferred-eligible")
        self.assertEqual(sorted(ops_called), ["status:laptop", "status:ocean"])
        self.assertTrue(details["ocean"]["reachable"])
        self.assertTrue(details["ocean"]["deferred"])

    def test_detects_dirty_checkout_lock_pending_gen_cache_and_enrollment_drift(self) -> None:
        # Make checkout dirty
        (self.repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

        # Hold checkout flock to simulate concurrent ks update
        lock_fd = os.open(str(self.repo), os.O_RDONLY)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lambda: (fcntl.flock(lock_fd, fcntl.LOCK_UN), os.close(lock_fd)))

        # Create a cached closure with changed enrollment hash for `ocean`
        cand_ocean = self.tmp / "cand-ocean"
        (cand_ocean / "etc/keystone").mkdir(parents=True)
        (cand_ocean / "etc/keystone/operator-fleet.json").write_text(
            json.dumps(
                {
                    "revision": self.rev,
                    "name": "ocean",
                    "fleet": "example/fleet",
                    "mode": "switch",
                    "enrollment": "b" * 64,  # changed from a*64!
                    "datasets": {},
                }
            ),
            encoding="utf-8",
        )

        def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
            self.assertEqual(payload["op"], "status")
            if h == "ocean":
                return self._valid_status("ocean", deferred=False)
            if h == "laptop":
                return self._valid_status("laptop", current="old", staged="pending-new")
            raise RuntimeError("ssh timeout")

        def probe_cache(h: str) -> str | None:
            if h == "ocean":
                return str(cand_ocean)
            if h == "laptop":
                raise signed_cache.SignedCacheVerificationError("bad signature")
            return None

        tracker = flow_metrics.FlowTracker()
        preflight.run_signed_dry_run_preflight(
            repo_root=self.repo,
            fleet="example/fleet",
            revision=self.rev,
            hosts=("ocean", "laptop", "maia"),
            modes={"ocean": "switch", "laptop": "switch", "maia": "switch"},
            plans={"ocean": self._plan(), "laptop": self._plan(), "maia": self._plan()},
            operator_client=str(self.client),
            offline=False,
            remote_signature=False,
            local_build=False,
            service_host="ocean",
            operator_request=op_req,
            select_operator_key=lambda: (_ for _ in ()).throw(RuntimeError("no connected key")),
            probe_signed_cache=probe_cache,
            tracker=tracker,
        )
        codes = {d.code for d in tracker.diagnostics}
        self.assertIn("DIRTY_CHECKOUT", codes)
        self.assertIn("CHECKOUT_LOCKED", codes)
        self.assertIn("NO_OPERATOR_KEY", codes)
        self.assertIn("PENDING_GENERATION", codes)
        self.assertIn("HOST_UNREACHABLE", codes)
        self.assertIn("DEFERRED_DISABLED", codes)
        self.assertIn("CACHE_VERIFY_FAILED", codes)
        self.assertIn("ENROLLMENT_MISMATCH", codes)
        self.assertGreaterEqual(tracker.error_count, 5)

    def test_ks_update_dry_run_json_returns_nonzero_on_preflight_errors_and_writes_no_timings(self) -> None:
        (self.repo / "fleet-trust.json").write_text(
            json.dumps({"operatorApproval": True, "fleet": "example/fleet", "modes": {"ocean": "switch"}}),
            encoding="utf-8",
        )
        (self.repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        state_dir = self.tmp / "state"
        cfg = update.parse_args(
            ["--dry-run", "--json", "--signed-plan", "ocean"],
            explicit_flake=str(self.repo),
            stdin_isatty=False,
            geteuid=lambda: 1000,
        )
        runner = update.UpdateRunner(cfg, local_host="workstation")
        runner.state_dir = str(state_dir)
        runner.operator_client = str(self.client)

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            patch.object(runner, "_read_current_system", return_value="cur"),
            patch.object(runner, "_operator_request", return_value=self._valid_status("ocean")),
            patch.object(runner, "select_operator_key", return_value="/home/test/.ssh/id_ed25519_sk_green"),
            patch.object(sys, "stdout", stdout_buf),
            patch.object(sys, "stderr", stderr_buf),
        ):
            rc = runner.run()
        runner.cleanup()

        self.assertEqual(rc, 1)
        self.assertFalse((state_dir / "timings.jsonl").exists(), "dry-run must not mutate timings.jsonl")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(payload["schemaVersion"], 2)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["dryRun"])
        self.assertIn("DIRTY_CHECKOUT", {d["code"] for d in payload["diagnostics"]})
        self.assertTrue(any(s["name"] == "preflight" for s in payload["spans"]))
        self.assertTrue(any(s["name"] == "plan" for s in payload["spans"]))


if __name__ == "__main__":
    unittest.main()
