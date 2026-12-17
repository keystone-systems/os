#!/usr/bin/env python3
"""Idempotent Kubernetes node self-taint reconciler with debounce.

Periodically runs a host-local check command. When the check exits 0, the
configured taint SHOULD be present on the node; when it exits non-zero (1..125),
the taint SHOULD be absent. Check execution errors (timeout, OSError, rc>=126)
fail closed and leave debounce state untouched.

Applies or removes the taint via conditional JSON Patch on /spec/taints guarded
by /metadata/resourceVersion so concurrent reconcilers or Kubernetes controllers
never overwrite each other's taints. Periodically re-reads live node state to
heal external drift without redundant PATCHes.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any


def log(msg: str) -> None:
    print(msg, flush=True)


def log_err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def has_taint(
    taints: list[dict[str, Any]],
    key: str,
    value: str,
    effect: str,
    *,
    match_value: bool = True,
) -> bool:
    for taint in taints:
        if taint.get("key") != key or taint.get("effect") != effect:
            continue
        if not match_value or taint.get("value", "") == value:
            return True
    return False


class SelfTaintReconciler:
    def __init__(
        self,
        *,
        node_name: str,
        taint_key: str,
        taint_value: str,
        taint_effect: str,
        kubeconfig: str,
        check_command: str,
        remove_debounce: int = 15,
        apply_debounce: int = 0,
        kubectl_bin: str = "kubectl",
        shell_bin: str = "/bin/sh",
        request_timeout: str = "10s",
        check_timeout: float = 10.0,
        kubectl_timeout: float = 15.0,
        resync_interval: float = 60.0,
    ) -> None:
        self.node_name = node_name
        self.taint_key = taint_key
        self.taint_value = taint_value
        self.taint_effect = taint_effect
        self.kubeconfig = kubeconfig
        self.check_command = check_command
        self.remove_debounce = remove_debounce
        self.apply_debounce = apply_debounce
        self.kubectl_bin = kubectl_bin
        self.shell_bin = shell_bin
        self.request_timeout = request_timeout
        self.check_timeout = check_timeout
        self.kubectl_timeout = kubectl_timeout
        self.resync_interval = resync_interval

        self.candidate_want: bool | None = None
        self.candidate_since: float | None = None
        self.synced_state: bool | None = None
        self.last_sync_at: float | None = None

    def _kubectl(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        cmd = [
            self.kubectl_bin,
            f"--kubeconfig={self.kubeconfig}",
            f"--request-timeout={self.request_timeout}",
            *args,
        ]
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.kubectl_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log_err(f"kubectl {' '.join(args[:2])} failed: {exc}")
            return None

    def run_check(self) -> bool | None:
        """Return True (taint wanted), False (taint unwanted), or None (probe error)."""
        try:
            proc = subprocess.run(
                [self.shell_bin, "-c", self.check_command],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.check_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log_err(f"check command error (failing closed): {exc}")
            return None

        if proc.returncode >= 126:
            detail = (proc.stderr or "").strip()
            log_err(f"check command returned rc={proc.returncode} (failing closed): {detail}")
            return None
        if proc.returncode != 0 and proc.stderr:
            log_err(f"check command stderr (rc={proc.returncode}): {proc.stderr.strip()}")
        return proc.returncode == 0

    def get_node_state(self) -> tuple[str, list[dict[str, Any]], bool] | None:
        """Return (resource_version, taints_list, had_taints_field) or None on error."""
        proc = self._kubectl("get", "node", self.node_name, "-o", "json")
        if proc is None:
            return None
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            log_err(f"kubectl get node {self.node_name} failed: {detail}")
            return None

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            log_err(f"failed to parse node JSON: {exc}")
            return None

        rv = str((data.get("metadata") or {}).get("resourceVersion") or "")
        if not rv:
            log_err("node JSON missing metadata.resourceVersion")
            return None

        raw_taints = (data.get("spec") or {}).get("taints")
        if raw_taints is None:
            return rv, [], False
        if not isinstance(raw_taints, list):
            log_err("unexpected non-list spec.taints in node JSON")
            return None
        return rv, raw_taints, True

    def patch_taints(
        self,
        resource_version: str,
        new_taints: list[dict[str, Any]],
        had_taints_field: bool,
    ) -> bool:
        ops = [
            {"op": "test", "path": "/metadata/resourceVersion", "value": resource_version},
            {
                "op": "replace" if had_taints_field else "add",
                "path": "/spec/taints",
                "value": new_taints,
            },
        ]
        proc = self._kubectl(
            "patch",
            "node",
            self.node_name,
            "--type=json",
            "-p",
            json.dumps(ops),
        )
        if proc is None:
            return False
        if proc.returncode == 0:
            return True
        detail = (proc.stderr or proc.stdout).strip()
        log_err(f"conditional node taint patch failed (will re-read): {detail}")
        return False

    def step(self, now: float | None = None) -> str:
        if now is None:
            now = time.monotonic()

        want = self.run_check()
        if want is None:
            return "check-error"

        if self.candidate_want != want:
            self.candidate_want = want
            self.candidate_since = now

        required = self.apply_debounce if want else self.remove_debounce
        assert self.candidate_since is not None
        if (now - self.candidate_since) < required:
            return "debouncing"

        needs_resync = (
            self.last_sync_at is None
            or (now - self.last_sync_at) >= self.resync_interval
        )
        if self.synced_state == want and not needs_resync:
            return "unchanged"

        if not os.access(self.kubeconfig, os.R_OK):
            log_err(f"kubeconfig not readable: {self.kubeconfig}")
            self.synced_state = None
            return "error"

        node_state = self.get_node_state()
        if node_state is None:
            self.synced_state = None
            return "error"
        rv, taints, had_taints_field = node_state

        if want:
            if has_taint(taints, self.taint_key, self.taint_value, self.taint_effect):
                if self.synced_state is not True:
                    log(
                        f"taint already present: {self.node_name} "
                        f"{self.taint_key}={self.taint_value}:{self.taint_effect}"
                    )
                self.synced_state = True
                self.last_sync_at = now
                return "already-tainted"

            new_taints = [
                t
                for t in taints
                if not (t.get("key") == self.taint_key and t.get("effect") == self.taint_effect)
            ]
            entry: dict[str, str] = {"key": self.taint_key, "effect": self.taint_effect}
            if self.taint_value != "":
                entry["value"] = self.taint_value
            new_taints.append(entry)

            if self.patch_taints(rv, new_taints, had_taints_field):
                log(f"taint applied: {self.node_name} {self.taint_key}={self.taint_value}:{self.taint_effect}")
                self.synced_state = True
                self.last_sync_at = now
                return "applied"
            self.synced_state = None
            return "error"

        if not has_taint(
            taints,
            self.taint_key,
            self.taint_value,
            self.taint_effect,
            match_value=False,
        ):
            if self.synced_state is not False:
                log(f"taint already absent: {self.node_name} {self.taint_key}:{self.taint_effect}")
            self.synced_state = False
            self.last_sync_at = now
            return "already-untainted"

        new_taints = [
            t
            for t in taints
            if not (t.get("key") == self.taint_key and t.get("effect") == self.taint_effect)
        ]
        if self.patch_taints(rv, new_taints, had_taints_field):
            log(f"taint removed: {self.node_name} {self.taint_key}:{self.taint_effect}")
            self.synced_state = False
            self.last_sync_at = now
            return "removed"
        self.synced_state = None
        return "error"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keystone K3s node self-taint reconciler")
    parser.add_argument("--node-name", required=True)
    parser.add_argument("--taint-key", required=True)
    parser.add_argument("--taint-value", default="true")
    parser.add_argument("--taint-effect", default="NoSchedule")
    parser.add_argument("--kubeconfig", required=True)
    check_group = parser.add_mutually_exclusive_group(required=True)
    check_group.add_argument("--check-command")
    check_group.add_argument("--check-command-file")
    parser.add_argument("--poll-interval", type=int, default=5)
    parser.add_argument("--remove-debounce", type=int, default=15)
    parser.add_argument("--apply-debounce", type=int, default=0)
    parser.add_argument("--resync-interval", type=int, default=60)
    parser.add_argument("--kubectl-bin", default="kubectl")
    parser.add_argument("--shell-bin", default="/bin/sh")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)

    if args.check_command_file:
        with open(args.check_command_file, encoding="utf-8") as fh:
            check_command = fh.read()
    else:
        check_command = args.check_command

    reconciler = SelfTaintReconciler(
        node_name=args.node_name,
        taint_key=args.taint_key,
        taint_value=args.taint_value,
        taint_effect=args.taint_effect,
        kubeconfig=args.kubeconfig,
        check_command=check_command,
        remove_debounce=args.remove_debounce,
        apply_debounce=args.apply_debounce,
        kubectl_bin=args.kubectl_bin,
        shell_bin=args.shell_bin,
        check_timeout=float(max(args.poll_interval, 10)),
        resync_interval=float(args.resync_interval),
    )

    if args.once:
        result = reconciler.step()
        return 1 if result in ("error", "check-error") else 0

    stop = threading.Event()

    def handle_signal(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    log(
        f"starting k3s self-taint reconciler: node={args.node_name} "
        f"taint={args.taint_key}={args.taint_value}:{args.taint_effect} "
        f"poll={args.poll_interval}s apply_debounce={args.apply_debounce}s "
        f"remove_debounce={args.remove_debounce}s resync={args.resync_interval}s"
    )
    while not stop.is_set():
        reconciler.step()
        stop.wait(args.poll_interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
