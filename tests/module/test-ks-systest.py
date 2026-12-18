#!/usr/bin/env python3
"""Unit tests for bin/ks-systest and dashboards/keystone-dashboard-systest.yaml."""

from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

KS_SYSTEST_PATH = Path(sys.argv[1])
DASHBOARD_PATH = Path(sys.argv[2])

loader = importlib.machinery.SourceFileLoader("ks_systest", str(KS_SYSTEST_PATH))
spec = importlib.util.spec_from_loader("ks_systest", loader)
assert spec is not None
ks_systest = importlib.util.module_from_spec(spec)
loader.exec_module(ks_systest)


def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7


def _snappy_decompress_literals(buf: bytes) -> bytes:
    """Minimal Snappy literal-only decoder for round-trip verification."""
    expected_len, idx = _read_varint(buf, 0)
    out = bytearray()
    while idx < len(buf):
        tag = buf[idx]
        idx += 1
        assert (tag & 0x03) == 0, "expected literal tag"
        code = tag >> 2
        if code < 60:
            length = code + 1
        elif code == 60:
            length = buf[idx] + 1
            idx += 1
        elif code == 61:
            length = int.from_bytes(buf[idx : idx + 2], "little") + 1
            idx += 2
        else:
            raise AssertionError(f"unexpected literal code {code}")
        out.extend(buf[idx : idx + length])
        idx += length
    assert len(out) == expected_len, f"length mismatch: {len(out)} != {expected_len}"
    return bytes(out)


def _decode_write_request(buf: bytes) -> list[tuple[dict[str, str], list[tuple[float, int]]]]:
    """Independent Prometheus WriteRequest protobuf decoder for verification."""
    series = []
    idx = 0
    while idx < len(buf):
        tag, idx = _read_varint(buf, idx)
        assert tag == ((1 << 3) | 2), f"unexpected WriteRequest tag {tag}"
        ts_len, idx = _read_varint(buf, idx)
        ts_end = idx + ts_len
        labels: dict[str, str] = {}
        samples: list[tuple[float, int]] = []
        while idx < ts_end:
            sub_tag, idx = _read_varint(buf, idx)
            sub_len, idx = _read_varint(buf, idx)
            sub_end = idx + sub_len
            if sub_tag == ((1 << 3) | 2):  # Label
                k = ""
                v = ""
                while idx < sub_end:
                    l_tag, idx = _read_varint(buf, idx)
                    l_len, idx = _read_varint(buf, idx)
                    val = buf[idx : idx + l_len].decode("utf-8")
                    idx += l_len
                    if l_tag == ((1 << 3) | 2):
                        k = val
                    elif l_tag == ((2 << 3) | 2):
                        v = val
                labels[k] = v
            elif sub_tag == ((2 << 3) | 2):  # Sample
                s_val = 0.0
                s_ts = 0
                while idx < sub_end:
                    s_tag, idx = _read_varint(buf, idx)
                    if s_tag == ((1 << 3) | 1):
                        s_val = struct.unpack("<d", buf[idx : idx + 8])[0]
                        idx += 8
                    elif s_tag == ((2 << 3) | 0):
                        s_ts, idx = _read_varint(buf, idx)
                samples.append((s_val, s_ts))
            else:
                raise AssertionError(f"unexpected TimeSeries tag {sub_tag}")
        series.append((labels, samples))
    return series


SAMPLE_SUMMARY = {
    "schema_version": 1,
    "run_id": "forgejo-99999",
    "timestamp_unix": 1766000000.0,
    "repo": "ks.systems/os",
    "commit_sha": "deadbeef1234",
    "ref": "main",
    "scenario": "standard-fleet",
    "fidelity": "fast",
    "source": "ci",
    "trigger": "pr",
    "runner_class": "workstation",
    "passed": True,
    "error": None,
    "total_duration_seconds": 142.5,
    "phases": [
        {"phase": "eval", "role": "fleet", "duration_seconds": 3.2, "status": "pass"},
        {"phase": "build", "role": "fleet", "duration_seconds": 12.1, "status": "pass"},
        # Repeated same-role nodes + repeated phase name to test deduplication
        {"phase": "boot_node", "role": "client", "node": "laptop-1", "duration_seconds": 10.0, "status": "pass"},
        {"phase": "boot_node", "role": "client", "node": "laptop-2", "duration_seconds": 11.5, "status": "pass"},
        {"phase": "retry_step", "role": "fleet", "duration_seconds": 1.5, "status": "fail"},
        {"phase": "retry_step", "role": "fleet", "duration_seconds": 2.5, "status": "pass"},
        {"phase": "total", "role": "fleet", "duration_seconds": 142.5, "status": "pass"},
    ],
    "suites": [
        {"suite": "boot", "passed": True, "duration_seconds": 25.0, "error": None},
        {"suite": "tailnet", "passed": True, "duration_seconds": 18.4, "error": None},
    ],
    "guest_boot": {
        "laptop-1": {
            "node": "laptop-1",
            "role": "client",
            "kernel_seconds": 1.2,
            "initrd_seconds": 2.4,
            "userspace_seconds": 14.8,
            "total_seconds": 18.4,
        },
        "laptop-2": {
            "node": "laptop-2",
            "role": "client",
            "kernel_seconds": 1.3,
            "initrd_seconds": 2.5,
            "userspace_seconds": 15.1,
            "total_seconds": 18.9,
        },
    },
    "resources": {
        "peak_rss_bytes": 4_000_000_000,
        "cpu_seconds": 88.2,
        "disk_used_bytes": 512_000_000,
        "closure_bytes_by_role": {"fleet": 2_100_000_000},
    },
}


class TestKsSystest(unittest.TestCase):
    def test_snappy_literal_roundtrip_boundaries(self) -> None:
        for size in (0, 1, 59, 60, 61, 255, 256, 257, 65536, 70000):
            payload = (b"abcdef0123456789" * ((size // 16) + 1))[:size]
            compressed = ks_systest.snappy_compress_literals(payload)
            self.assertEqual(_snappy_decompress_literals(compressed), payload)

    def test_build_metric_samples_bounded_and_deduplicated(self) -> None:
        samples = ks_systest.build_metric_samples(SAMPLE_SUMMARY)
        pb = ks_systest.encode_prom_write_request(samples)
        decoded = _decode_write_request(pb)
        self.assertEqual(len(decoded), len(samples))

        # Repeated phase with same (phase, role) must be summed into a single series.
        retry_series = [
            (labels, vals)
            for labels, vals in decoded
            if labels.get("__name__") == "keystone_systest_phase_duration_seconds"
            and labels.get("phase") == "retry_step"
        ]
        self.assertEqual(len(retry_series), 1)
        self.assertAlmostEqual(retry_series[0][1][0][0], 4.0)

        # Two client nodes must produce distinct series keyed by `node`.
        client_boot = [
            labels["node"]
            for labels, _vals in decoded
            if labels.get("__name__") == "keystone_systest_guest_boot_seconds"
            and labels.get("stage") == "total"
        ]
        self.assertEqual(sorted(client_boot), ["laptop-1", "laptop-2"])

        for labels, _vals in decoded:
            for k in labels:
                self.assertIn(k, ks_systest.ALLOWED_METRIC_LABELS)

    def test_encode_prom_write_request_rejects_disallowed_and_duplicate(self) -> None:
        with self.assertRaises(ValueError):
            ks_systest.encode_prom_write_request(
                [
                    {
                        "name": "keystone_systest_run_passed",
                        "labels": {"run_id": "12345"},
                        "value": 1.0,
                        "timestamp_ms": 1766000000000,
                    }
                ]
            )
        dup = {
            "name": "keystone_systest_run_passed",
            "labels": {"repo": "ks.systems/os"},
            "value": 1.0,
            "timestamp_ms": 1766000000000,
        }
        with self.assertRaises(ValueError):
            ks_systest.encode_prom_write_request([dup, dup])

    def test_redact_url_strips_credentials_and_query(self) -> None:
        self.assertEqual(
            ks_systest.redact_url("https://user:secret@prometheus.ncrmro.com:8443/api/v1/write?token=abc#frag"),
            "https://prometheus.ncrmro.com:8443/api/v1/write",
        )

    def test_loki_payload(self) -> None:
        push = ks_systest.build_loki_push_payload(SAMPLE_SUMMARY)
        stream = push["streams"][0]["stream"]
        self.assertEqual(stream["app"], "keystone-systest")
        self.assertEqual(stream["status"], "pass")
        self.assertNotIn("run_id", stream)
        body = json.loads(push["streams"][0]["values"][0][1])
        self.assertEqual(body["run_id"], "forgejo-99999")

    def test_dry_run_summary_rejected_by_push_and_publish(self) -> None:
        dry_summary = {**SAMPLE_SUMMARY, "dry_run": True}
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_path = Path(tmpdir) / "dry-run-summary.json"
            summary_path.write_text(json.dumps(dry_summary), encoding="utf-8")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = ks_systest.cmd_push(
                    argparse.Namespace(
                        summary=str(summary_path),
                        prom_url="http://127.0.0.1:1/api/v1/write",
                        loki_url="http://127.0.0.1:1/loki/api/v1/push",
                    )
                )
            self.assertNotEqual(rc, 0)
            self.assertIn("dry-run", err.getvalue().lower())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = ks_systest.publish_telemetry(
                dry_summary,
                prom_url="http://127.0.0.1:1/api/v1/write",
                loki_url="http://127.0.0.1:1/loki/api/v1/push",
                strict=True,
            )
        self.assertEqual(rc, 0)
        self.assertIn("dry-run", err.getvalue().lower())

    def test_dashboard_configmap_admission_and_promql_contract(self) -> None:
        text = DASHBOARD_PATH.read_text(encoding="utf-8")
        self.assertIn("name: keystone-dashboard-systest", text)
        self.assertIn("namespace: monitoring", text)
        self.assertIn('grafana_dashboard: "1"', text)
        self.assertNotIn("grafana_alert", text)
        self.assertNotIn("grafana_datasource", text)
        self.assertIn("grafana_folder: /tmp/dashboards/keystone/systest", text)
        self.assertIn("keystone-dashboard-systest.json: |", text)
        # Ensure Mimir-breaking `${repo:regex}` escapes are never reintroduced.
        self.assertNotIn(":regex}", text)

        marker = "keystone-dashboard-systest.json: |\n"
        raw_json = "\n".join(
            line[4:] if line.startswith("    ") else line
            for line in text.split(marker, 1)[1].splitlines()
        )
        dashboard = json.loads(raw_json)
        self.assertEqual(dashboard["uid"], "keystone-systest")
        self.assertGreaterEqual(len(dashboard["panels"]), 8)
        for panel in dashboard["panels"]:
            uid = panel["datasource"]["uid"]
            self.assertIn(uid, ("prometheus", "loki"))
            if panel["type"] == "timeseries":
                for target in panel["targets"]:
                    self.assertIn("last_over_time(", target["expr"])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
