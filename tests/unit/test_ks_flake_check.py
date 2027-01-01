"""Unit tests for bin/ks-flake-check parallel path-scoped check runner."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "bin" / "ks-flake-check"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("ks_flake_check", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("ks_flake_check", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ks_flake_check"] = mod
    loader.exec_module(mod)
    return mod


class KsFlakeCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()
        cls.sample_checks = [
            "airplay-evaluation",
            "approve-exec-script",
            "binary-cache-merge",
            "boot-observer-runtime",
            "flake-lock-hygiene",
            "fleet-signers",
            "formatting",
            "hardware-key-audit",
            "hardware-keys",
            "installer-manifest",
            "installer-script",
            "keystone-fingerprint-menu",
            "keystone-installer",
            "keystone-secrets-menu",
            "keystone-update-approve-flow",
            "ks-age-identity",
            "ks-cli",
            "ks-dotfiles",
            "ks-hardware-key-register",
            "ks-systest",
            "operator-fleet",
            "os-evaluation",
            "os-signed-cache",
            "out-of-band-home",
            "pcr-posture-matrix",
            "polkit-keystone-approve-cache",
            "polkit-update-session-inhibit",
            "remote-admin-script",
            "server-evaluation",
            "template-evaluation",
            "template-special-args",
            "template-update-channel",
            "zrepl-backup-evaluation",
        ]

    def test_changelog_only_pr_runs_hygiene_only(self) -> None:
        mode, selected = self.mod.select_checks(
            self.sample_checks,
            ["docs/changelog/2027-01-01T090000Z-example.md"],
        )
        self.assertEqual(mode, "scoped")
        self.assertEqual(set(selected), {"formatting", "flake-lock-hygiene"})

    def test_docs_consumed_by_checks_fail_closed_to_full_suite(self) -> None:
        for path in ("docs/os/pcr-posture-matrix.md", "docs/script.sh", "README.md"):
            mode, selected = self.mod.select_checks(self.sample_checks, [path])
            self.assertEqual(mode, "full", f"expected full suite for {path}")
            self.assertEqual(set(selected), set(self.sample_checks))

    def test_ks_cli_pr_selects_cli_checks_and_lpt_orders(self) -> None:
        mode, selected = self.mod.select_checks(
            self.sample_checks,
            ["packages/ks/ks_cli/update.py", "tests/unit/test_approval_handoff.py"],
        )
        self.assertEqual(mode, "scoped")
        self.assertIn("ks-cli", selected)
        self.assertIn("formatting", selected)
        self.assertIn("flake-lock-hygiene", selected)
        self.assertNotIn("os-evaluation", selected)
        self.assertNotIn("out-of-band-home", selected)
        self.assertLess(selected.index("ks-cli"), selected.index("flake-lock-hygiene"))

    def test_core_or_unmatched_file_fails_closed_to_full_suite(self) -> None:
        for path in (
            "flake.nix",
            "flake.lock",
            "packages/ks/default.nix",
            "modules/os/storage.nix",
            ".forgejo/workflows/validate.yaml",
            "templates/default/flake.nix",
            "tests/module/airplay-evaluation.nix",
        ):
            mode, selected = self.mod.select_checks(self.sample_checks, [path])
            self.assertEqual(mode, "full", f"expected full suite for {path}")
            self.assertEqual(set(selected), set(self.sample_checks))
            self.assertEqual(selected[0], "out-of-band-home")
            self.assertEqual(selected[1], "os-evaluation")

    def test_force_all_and_missing_diff_run_full_suite(self) -> None:
        mode_all, sel_all = self.mod.select_checks(
            self.sample_checks, ["docs/changelog/2027-01-01T090000Z-example.md"], force_all=True
        )
        self.assertEqual(mode_all, "full")
        self.assertEqual(len(sel_all), len(self.sample_checks))

        mode_none, sel_none = self.mod.select_checks(self.sample_checks, None)
        self.assertEqual(mode_none, "full")
        self.assertEqual(len(sel_none), len(self.sample_checks))

    def test_rename_from_core_path_to_changelog_reports_both_paths_and_fails_closed(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-flake-check-rename-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(tmp), *args],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            return res.stdout.strip()

        subprocess.run(["git", "init", "-b", "main", str(tmp)], check=True, capture_output=True, env=env)
        (tmp / "modules/os").mkdir(parents=True)
        (tmp / "modules/os/sample.nix").write_text("{ ... }: {}\n", encoding="utf-8")
        git("add", "modules/os/sample.nix")
        git("commit", "-m", "initial")
        base_sha = git("rev-parse", "HEAD")

        (tmp / "docs/changelog").mkdir(parents=True)
        git("mv", "modules/os/sample.nix", "docs/changelog/2027-01-01T090000Z-sample.md")
        git("commit", "-m", "move core file into changelog")

        changed = self.mod.changed_files_since(tmp, base_sha)
        self.assertIsNotNone(changed)
        assert changed is not None
        self.assertIn("modules/os/sample.nix", changed)
        self.assertIn("docs/changelog/2027-01-01T090000Z-sample.md", changed)
        mode, selected = self.mod.select_checks(self.sample_checks, changed)
        self.assertEqual(mode, "full")
        self.assertEqual(set(selected), set(self.sample_checks))

    def test_discovery_failure_fails_closed_instead_of_returning_empty(self) -> None:
        with patch.object(
            self.mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["nix"], 1, stdout="", stderr="error: syntax error in flake.nix"),
        ):
            with self.assertRaises(RuntimeError) as cm:
                self.mod.discover_checks(REPO_ROOT, "x86_64-linux")
            self.assertIn("syntax error", str(cm.exception))
            rc = self.mod.main(["--repo", str(REPO_ROOT), "--all"])
            self.assertEqual(rc, 1)

    def test_missing_required_check_raises_instead_of_silently_dropping(self) -> None:
        without_formatting = [c for c in self.sample_checks if c != "formatting"]
        with self.assertRaises(RuntimeError) as cm:
            self.mod.select_checks(without_formatting, ["docs/changelog/2027-01-01T090000Z-example.md"])
        self.assertIn("formatting", str(cm.exception))

        without_ks_cli = [c for c in self.sample_checks if c != "ks-cli"]
        with self.assertRaises(RuntimeError) as cm2:
            self.mod.select_checks(without_ks_cli, ["packages/ks/ks_cli/update.py"])
        self.assertIn("ks-cli", str(cm2.exception))


if __name__ == "__main__":
    unittest.main()
