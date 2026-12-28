"""Unit tests for modules/os/scripts/ks-tpm-quote.py."""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "modules" / "os" / "scripts" / "ks-tpm-quote.py"
SPEC = importlib.util.spec_from_file_location("ks_tpm_quote", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class TestKsTpmQuote(unittest.TestCase):
    def test_pcr_profile_mapping(self) -> None:
        self.assertEqual(MOD.pcr_list_arg("public-7-11"), "sha256:7,11")
        self.assertEqual(MOD.pcr_list_arg("essential"), "sha256:1,7,15")
        self.assertEqual(MOD.pcr_list_arg("hardened"), "sha256:0,1,2,7,11,15")
        with self.assertRaises(ValueError):
            MOD.pcr_list_arg("unknown")

    def test_quote_verify_and_prometheus_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest = tmp_path / "ro-crate-metadata.json"
            manifest.write_text('{"@id":"./"}\n', encoding="utf-8")
            ak_pub = tmp_path / "ak.pub"
            ak_pub.write_bytes(b"fake-ak-pub")

            def fake_quote_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                if cmd[0] == "tpm2_quote":
                    for flag, payload in (("-m", b"msg"), ("-s", b"sig"), ("-o", b"pcrs")):
                        Path(cmd[cmd.index(flag) + 1]).write_bytes(payload)
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                if cmd[0] == "tpm2_checkquote":
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                raise AssertionError(f"Unexpected command: {cmd}")

            receipt = MOD.quote_manifest(
                ak_context="0x81010002",
                manifest_path=manifest,
                nonce="challenge-123",
                profile="public-7-11",
                runner=fake_quote_runner,
            )
            self.assertEqual(receipt["pcr_list"], "sha256:7,11")
            self.assertTrue(MOD.verify_receipt(receipt=receipt, ak_pub_path=ak_pub, runner=fake_quote_runner))

            prom = MOD.render_prometheus_metrics({"public-7-11": True, "hardened": False}, timestamp=1798478400)
            self.assertIn('keystone_trust_quote_verified{pcr_profile="public-7-11"} 1', prom)
            self.assertIn('keystone_trust_quote_verified{pcr_profile="hardened"} 0', prom)
            self.assertIn('keystone_trust_quote_timestamp_seconds{pcr_profile="public-7-11"} 1798478400', prom)


if __name__ == "__main__":
    unittest.main()
