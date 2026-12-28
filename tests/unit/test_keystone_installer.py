#!/usr/bin/env python3
"""Regression tests for bin/keystone-installer disk enumeration and erase confirmation."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER_PATH = Path(
    os.environ.get(
        "KEYSTONE_INSTALLER",
        str(Path(__file__).resolve().parents[2] / "bin" / "keystone-installer"),
    )
)


def extract_disk_apply_expr(script_text: str) -> str:
    match = re.search(
        r'disk_json="\$\(nix eval --json "\$\{flake_root\}#nixosConfigurations\.\$\{host\}\.config" --apply \'(.*?)\'\)"',
        script_text,
        re.S,
    )
    assert match is not None, "could not find disk_json --apply expression in bin/keystone-installer"
    # Undo single-quoted bash escaping ('\'' -> ')
    return match.group(1).replace("'\\''", "'")


class KeystoneInstallerTests(unittest.TestCase):
    def test_disk_merge_expression_deduplicates_boot_and_datapool_preserving_order(self) -> None:
        expr = extract_disk_apply_expr(INSTALLER_PATH.read_text(encoding="utf-8"))
        nix_test = f"""
        let
          fn = {expr};
        in
        fn {{
          keystone.os.storage.devices = [ "/dev/nvme0n1" "/dev/nvme0n1" ];
          disko.devices.disk = {{
            disk0.device = "/dev/nvme0n1";
            bay0.device = "/dev/sda";
            bay1.device = "/dev/sdb";
            bay1_dup.device = "/dev/sdb";
            bay0_dup.device = "/dev/sda";
          }};
        }}
        """
        proc = subprocess.run(
            ["nix-instantiate", "--option", "store", "dummy://", "--eval", "--strict", "--json", "-E", nix_test],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(proc.stdout), ["/dev/nvme0n1", "/dev/sda", "/dev/sdb"])

    def test_confirmation_prompt_lists_boot_and_two_bays_once_each(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ks-installer-test-") as tmp:
            tmp_path = Path(tmp)
            stub_bin = tmp_path / "bin"
            stub_bin.mkdir()
            flake_dir = tmp_path / "flake"
            flake_dir.mkdir()
            (flake_dir / "flake.nix").write_text("{}\n", encoding="utf-8")
            ssh_key = tmp_path / "id_ed25519"
            ssh_key.write_text("dummy\n", encoding="utf-8")
            ssh_key.chmod(0o600)
            unlock_key = tmp_path / "unlock-key"
            unlock_key.write_text("test-unlock-key\n", encoding="utf-8")
            unlock_key.chmod(0o600)
            state_dir = tmp_path / "state"
            state_dir.mkdir()

            expr = extract_disk_apply_expr(INSTALLER_PATH.read_text(encoding="utf-8"))
            nix_real = shutil.which("nix-instantiate")
            assert nix_real is not None, "nix-instantiate not found on PATH"

            bash_real = shutil.which("bash")
            assert bash_real is not None, "bash not found on PATH"

            def write_stub(name: str, body: str) -> None:
                p = stub_bin / name
                p.write_text(f"#!{bash_real}\nset -euo pipefail\n" + body, encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR)

            write_stub(
                "ssh",
                """
if [[ "$*" == *"lsblk"* ]]; then
  echo "nvme0n1 /dev/nvme0n1 16G QEMU NVMe ks-nvme-0 nvme disk"
  echo "sda     /dev/sda      8G QEMU DISK ks-bay-0  scsi disk"
  echo "sdb     /dev/sdb      8G QEMU DISK ks-bay-1  scsi disk"
fi
exit 0
""",
            )
            write_stub("ssh-keyscan", "exit 0\n")
            write_stub(
                "nix",
                f"""
if [[ "$1" == "eval" && "$2" == "--json" && "$3" == *".config" && "$4" == "--apply" ]]; then
  expr="$5"
  exec {nix_real} --option store dummy:// --eval --strict --json -E "
    let fn = $expr;
    in fn {{
      keystone.os.storage.devices = [ \\"/dev/nvme0n1\\" \\"/dev/nvme0n1\\" ];
      disko.devices.disk = {{
        disk0.device = \\"/dev/nvme0n1\\";
        bay0.device = \\"/dev/sda\\";
        bay1.device = \\"/dev/sdb\\";
        bay_dup.device = \\"/dev/sdb\\";
      }};
    }}
  "
elif [[ "$1" == "eval" && "$2" == "--raw" && "$3" == *"luksPasswordFile" ]]; then
  printf '/run/keystone-install-luks-key'
elif [[ "$1" == "eval" && "$2" == "--raw" && "$3" == *"adminUsername" ]]; then
  printf 'admin'
elif [[ "$1" == "eval" && "$2" == "--json" && "$3" == *"authorizedKeys.keys" ]]; then
  printf '["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey"]'
else
  echo "unexpected nix call: $*" >&2
  exit 99
fi
""",
            )
            write_stub("git", "exit 0\n")

            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
            env["HOME"] = str(tmp_path)

            # Exercise the real installer up to the interactive confirmation prompt.
            proc = subprocess.run(
                [
                    "bash",
                    str(INSTALLER_PATH),
                    "install",
                    "--target",
                    "192.0.2.10",
                    "--flake",
                    f"{flake_dir}#nas",
                    "--ssh-key",
                    str(ssh_key),
                    "--unlock-key-file",
                    str(unlock_key),
                    "--state",
                    str(state_dir),
                ],
                input="no\n",
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertIn(
                "The following configured disks will be erased:\n"
                "  /dev/nvme0n1\n"
                "  /dev/sda\n"
                "  /dev/sdb\n",
                combined,
            )
            self.assertIn(
                "Type this exact line to continue:\nERASE nas /dev/nvme0n1 /dev/sda /dev/sdb\n",
                combined,
            )


if __name__ == "__main__":
    unittest.main()
