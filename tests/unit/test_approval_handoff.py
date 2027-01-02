"""Unit tests for the Approval Handoff FSM, PTY driver, notifications, and latency cuts."""

from __future__ import annotations

import io
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ks_cli import approval_handoff, operator_plan


class ApprovalHandoffFsmTests(unittest.TestCase):
    def test_happy_path_pin_and_touch_transitions(self) -> None:
        snap = approval_handoff.HandoffSnapshot()
        self.assertEqual(snap.state, approval_handoff.HandoffState.IDLE)

        snap, eff = approval_handoff.transition(
            snap, approval_handoff.StartPreparing("fleet", ("ocean", "laptop"), deferred=True)
        )
        self.assertEqual(snap.state, approval_handoff.HandoffState.PREPARING)
        self.assertEqual(eff, ())

        snap, eff = approval_handoff.transition(
            snap,
            approval_handoff.PlanReady(
                key_label="id_ed25519_sk_green",
                plan_summary="fleet @ deadbeef",
                hosts=("ocean", "laptop"),
            ),
        )
        self.assertEqual(snap.state, approval_handoff.HandoffState.HANDOFF_READY)
        self.assertTrue(any(isinstance(e, approval_handoff.NotifyOperator) for e in eff))
        self.assertTrue(
            any(isinstance(e, approval_handoff.RecordMilestone) and e.name == "authHandoff" for e in eff)
        )

        snap, _ = approval_handoff.transition(snap, approval_handoff.PinPromptDetected("Enter PIN"))
        self.assertEqual(snap.state, approval_handoff.HandoffState.AWAITING_PIN)

        snap, eff = approval_handoff.transition(snap, approval_handoff.PinSubmitted())
        self.assertEqual(snap.state, approval_handoff.HandoffState.AWAITING_TOUCH)
        touch_lines = [e.text for e in eff if isinstance(e, approval_handoff.EmitLine)]
        self.assertTrue(any("touch your blinking YubiKey" in ln for ln in touch_lines))
        self.assertTrue(any(isinstance(e, approval_handoff.NotifyOperator) for e in eff))

        snap, _ = approval_handoff.transition(snap, approval_handoff.SignerSucceeded())
        self.assertEqual(snap.state, approval_handoff.HandoffState.SIGNED)

        snap, _ = approval_handoff.transition(snap, approval_handoff.VerifyStarted())
        self.assertEqual(snap.state, approval_handoff.HandoffState.VERIFYING)

        snap, eff = approval_handoff.transition(
            snap, approval_handoff.VerifySucceeded(("ocean", "laptop"))
        )
        self.assertEqual(snap.state, approval_handoff.HandoffState.APPROVED)
        self.assertTrue(
            any(isinstance(e, approval_handoff.RecordMilestone) and e.name == "approvalVerified" for e in eff)
        )
        self.assertEqual(
            [r.to_state for r in snap.history],
            [
                approval_handoff.HandoffState.PREPARING,
                approval_handoff.HandoffState.HANDOFF_READY,
                approval_handoff.HandoffState.AWAITING_PIN,
                approval_handoff.HandoffState.AWAITING_TOUCH,
                approval_handoff.HandoffState.SIGNED,
                approval_handoff.HandoffState.VERIFYING,
                approval_handoff.HandoffState.APPROVED,
            ],
        )

    def test_pinless_key_skips_pin_state(self) -> None:
        snap = approval_handoff.HandoffSnapshot()
        snap, _ = approval_handoff.transition(
            snap, approval_handoff.PlanReady("id_ed25519_sk_touchonly", "summary", ("ocean",))
        )
        snap, eff = approval_handoff.transition(
            snap, approval_handoff.PresencePromptDetected("Confirm user presence")
        )
        self.assertEqual(snap.state, approval_handoff.HandoffState.AWAITING_TOUCH)
        self.assertTrue(
            any(isinstance(e, approval_handoff.EmitLine) and "Touch your blinking YubiKey" in e.text for e in eff)
        )
        snap, _ = approval_handoff.transition(snap, approval_handoff.SignerSucceeded())
        snap, _ = approval_handoff.transition(snap, approval_handoff.VerifySucceeded(("ocean",)))
        self.assertEqual(snap.state, approval_handoff.HandoffState.APPROVED)

    def test_retry_decline_and_exhaustion(self) -> None:
        snap = approval_handoff.HandoffSnapshot()
        snap, _ = approval_handoff.transition(
            snap, approval_handoff.PlanReady("k1", "s", ("ocean",), max_attempts=2)
        )
        snap, _ = approval_handoff.transition(snap, approval_handoff.PinPromptDetected())
        snap, _ = approval_handoff.transition(snap, approval_handoff.SignerFailed("wrong PIN", can_retry=True))
        self.assertEqual(snap.state, approval_handoff.HandoffState.RETRY_PROMPT)

        # Retry accepted -> attempt 2
        snap2, _ = approval_handoff.transition(snap, approval_handoff.RetryAccepted("k2"))
        self.assertEqual(snap2.state, approval_handoff.HandoffState.HANDOFF_READY)
        self.assertEqual(snap2.attempt, 2)
        self.assertEqual(snap2.key_label, "k2")

        # Exhausted on attempt 2 -> FAILED directly
        snap2, _ = approval_handoff.transition(
            snap2, approval_handoff.SignerFailed("touch timeout", can_retry=True)
        )
        self.assertEqual(snap2.state, approval_handoff.HandoffState.FAILED)

        # Declining retry -> CANCELLED
        snap_declined, _ = approval_handoff.transition(snap, approval_handoff.RetryDeclined())
        self.assertEqual(snap_declined.state, approval_handoff.HandoffState.CANCELLED)

    def test_illegal_transitions_raise(self) -> None:
        snap = approval_handoff.HandoffSnapshot()
        with self.assertRaises(approval_handoff.InvalidTransitionError):
            approval_handoff.transition(snap, approval_handoff.PinSubmitted())
        with self.assertRaises(approval_handoff.InvalidTransitionError):
            approval_handoff.transition(snap, approval_handoff.VerifySucceeded(("ocean",)))

        # Cannot transition out of terminal state
        snap, _ = approval_handoff.transition(snap, approval_handoff.Cancelled("done"))
        with self.assertRaises(approval_handoff.InvalidTransitionError):
            approval_handoff.transition(snap, approval_handoff.Expired())

    def test_notifications_respect_tty_and_desktop_env(self) -> None:
        class FakeTty(io.StringIO):
            def isatty(self) -> bool:
                return True

        buf = FakeTty()
        calls: list[list[str]] = []

        channels = approval_handoff.send_operator_notification(
            "Keystone Approval Required",
            "Enter PIN and touch",
            urgency="critical",
            bell=True,
            stderr=buf,
            env={"TERM": "xterm-256color", "WAYLAND_DISPLAY": "wayland-1"},
            which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
            run_cmd=lambda cmd, **_kw: calls.append(list(cmd)),
        )
        self.assertEqual(channels, ["bell", "osc9", "notify-send"])
        self.assertIn("\a", buf.getvalue())
        self.assertIn("\x1b]9;Keystone Approval Required: Enter PIN and touch\x07", buf.getvalue())
        self.assertEqual(calls[0][0], "/usr/bin/notify-send")

        # Headless / non-TTY / no DISPLAY -> zero desktop calls, never raises
        calls.clear()
        non_tty = io.StringIO()
        channels_headless = approval_handoff.send_operator_notification(
            "Title",
            "Body",
            stderr=non_tty,
            env={"TERM": "dumb"},
            which=lambda _name: "/usr/bin/notify-send",
            run_cmd=lambda cmd, **_kw: calls.append(list(cmd)),
        )
        self.assertEqual(channels_headless, [])
        self.assertEqual(calls, [])

    def test_pty_handoff_detects_pin_to_touch_and_never_leaks_pin(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-pty-unit-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        gate = tmp / "gate"
        shim = tmp / "shim.py"
        secret_pin = "445566"
        shim.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys, termios, time
from pathlib import Path
plan = json.loads(sys.stdin.read())
time.sleep(0.15)  # delay startup to test early-typing PIN secrecy
fd = os.open("/dev/tty", os.O_RDWR)
old = termios.tcgetattr(fd)
try:
    m = list(old); m[3] = int(m[3]) & ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSANOW, m)
    os.write(fd, b"Enter PIN for ED25519-SK key test: ")
    b = bytearray()
    while True:
        c = os.read(fd, 1)
        if not c or c in (b"\\r", b"\\n"):
            break
        b.extend(c)
finally:
    termios.tcsetattr(fd, termios.TCSANOW, old)
    os.close(fd)
if b.decode() != {secret_pin!r}:
    sys.stderr.write("\\nPIN verification failed\\n")
    sys.exit(1)
while not Path({str(gate)!r}).exists():
    time.sleep(0.01)
sys.stdout.write(json.dumps({{"message": json.dumps(plan), "signature": "SIG"}}))
sys.stdout.flush()
""",
            encoding="utf-8",
        )
        os.chmod(shim, 0o755)

        outer_master, outer_slave = pty.openpty()
        captured = bytearray()
        stop = threading.Event()

        def _drain() -> None:
            while not stop.is_set():
                r, _, _ = select.select([outer_master], [], [], 0.02)
                if r:
                    try:
                        chunk = os.read(outer_master, 4096)
                        if chunk:
                            captured.extend(chunk)
                    except OSError:
                        break

        t_read = threading.Thread(target=_drain, daemon=True)
        t_read.start()

        pin_ev = threading.Event()
        touch_ev = threading.Event()
        slave_f = os.fdopen(os.dup(outer_slave), "w", encoding="utf-8", buffering=1)

        def _on_change(snap: approval_handoff.HandoffSnapshot, _ev: approval_handoff.HandoffEvent) -> None:
            if snap.state == approval_handoff.HandoffState.AWAITING_PIN:
                pin_ev.set()
            elif snap.state == approval_handoff.HandoffState.AWAITING_TOUCH:
                touch_ev.set()

        ctrl = approval_handoff.HandoffController(stderr=slave_f, on_state_change=_on_change)
        ctrl.dispatch(approval_handoff.PlanReady("test_key", "plan", ("ocean",)))

        res_box: dict[str, object] = {}

        def _run() -> None:
            res_box["out"] = approval_handoff.sign_plan_with_pty_handoff(
                [sys.executable, str(shim)],
                json.dumps({"ok": True}),
                ctrl,
                env={**os.environ, "TERM": "xterm-256color", "KS_DISABLE_DESKTOP_NOTIFY": "1"},
                stdin_fd=outer_slave,
                stderr_fd=outer_slave,
                pin_submit_debounce_s=0.06,
            )

        t_sign = threading.Thread(target=_run, daemon=True)
        t_sign.start()
        # Wait for sign_plan_with_pty_handoff to configure TTY and spawn delayed signer,
        # then type early stray secret BEFORE Enter PIN prompt appears: must NEVER echo or leak!
        time.sleep(0.04)
        os.write(outer_master, b"EARLYSECRET")
        self.assertTrue(pin_ev.wait(timeout=5.0))
        os.write(outer_master, (secret_pin + "\r").encode("utf-8"))
        self.assertTrue(touch_ev.wait(timeout=5.0))
        gate.write_text("1", encoding="utf-8")
        t_sign.join(timeout=5.0)
        stop.set()
        t_read.join(timeout=2.0)
        slave_f.close()
        os.close(outer_slave)
        os.close(outer_master)

        self.assertEqual(res_box["out"], {"message": '{"ok": true}', "signature": "SIG"})
        self.assertNotIn(b"EARLYSECRET", captured)
        self.assertNotIn(secret_pin.encode("utf-8"), captured)
        self.assertIn(b"touch your blinking YubiKey now to approve", captured)

    def test_wrong_pin_immediate_exit_never_emits_false_touch_banner(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-pty-wrongpin-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        shim = tmp / "shim.py"
        shim.write_text(
            """#!/usr/bin/env python3
import json, os, sys, termios
_ = json.loads(sys.stdin.read())
fd = os.open("/dev/tty", os.O_RDWR)
old = termios.tcgetattr(fd)
try:
    m = list(old); m[3] = int(m[3]) & ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSANOW, m)
    os.write(fd, b"Enter PIN for ED25519-SK key test: ")
    while True:
        c = os.read(fd, 1)
        if not c or c in (b"\\r", b"\\n"):
            break
finally:
    termios.tcsetattr(fd, termios.TCSANOW, old)
    os.close(fd)
sys.stderr.write("\\nPIN verification failed\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )
        os.chmod(shim, 0o755)
        outer_master, outer_slave = pty.openpty()
        captured = bytearray()
        stop = threading.Event()

        def _drain() -> None:
            while not stop.is_set():
                r, _, _ = select.select([outer_master], [], [], 0.02)
                if r:
                    try:
                        chunk = os.read(outer_master, 4096)
                        if chunk:
                            captured.extend(chunk)
                    except OSError:
                        break

        t_read = threading.Thread(target=_drain, daemon=True)
        t_read.start()
        pin_ev = threading.Event()
        slave_f = os.fdopen(os.dup(outer_slave), "w", encoding="utf-8", buffering=1)
        ctrl = approval_handoff.HandoffController(
            stderr=slave_f,
            on_state_change=lambda snap, _ev: pin_ev.set() if snap.state == approval_handoff.HandoffState.AWAITING_PIN else None,
        )
        ctrl.dispatch(approval_handoff.PlanReady("test_key", "plan", ("ocean",)))
        err_box: list[BaseException] = []

        def _run() -> None:
            try:
                approval_handoff.sign_plan_with_pty_handoff(
                    [sys.executable, str(shim)],
                    json.dumps({"ok": True}),
                    ctrl,
                    env={**os.environ, "TERM": "xterm-256color", "KS_DISABLE_DESKTOP_NOTIFY": "1"},
                    stdin_fd=outer_slave,
                    stderr_fd=outer_slave,
                    pin_submit_debounce_s=0.50,
                )
            except BaseException as exc:
                err_box.append(exc)

        t_sign = threading.Thread(target=_run, daemon=True)
        t_sign.start()
        self.assertTrue(pin_ev.wait(timeout=15.0))
        os.write(outer_master, b"000000\r")
        t_sign.join(timeout=15.0)
        stop.set()
        t_read.join(timeout=5.0)
        slave_f.close()
        os.close(outer_slave)
        os.close(outer_master)

        self.assertTrue(err_box and isinstance(err_box[0], RuntimeError))
        self.assertNotEqual(ctrl.state, approval_handoff.HandoffState.AWAITING_TOUCH)
        self.assertNotIn(b"000000", captured)
        self.assertNotIn(b"touch your blinking YubiKey", captured)

    def test_delayed_rejection_and_repeated_prompt_accepts_second_pin(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-pty-reprompt-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        shim = tmp / "shim.py"
        shim.write_text(
            """#!/usr/bin/env python3
import json, os, sys, termios, time
plan = json.loads(sys.stdin.read())
fd = os.open("/dev/tty", os.O_RDWR)

def read_secret(prompt: bytes) -> str:
    old = termios.tcgetattr(fd)
    try:
        m = list(old); m[3] = int(m[3]) & ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, m)
        os.write(fd, prompt)
        b = bytearray()
        while True:
            c = os.read(fd, 1)
            if not c or c in (b"\\r", b"\\n"):
                break
            b.extend(c)
        return b.decode()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)

first = read_secret(b"Enter PIN for ED25519-SK key test: ")
assert first == "111111"
# Simulate delayed rejection (> debounce) followed by a non-matching prompt
time.sleep(0.12)
second = read_secret(b"Try again: ")
assert second == "222222"
os.close(fd)
sys.stdout.write(json.dumps({"message": json.dumps(plan), "signature": "SIG2"}))
sys.stdout.flush()
""",
            encoding="utf-8",
        )
        os.chmod(shim, 0o755)
        outer_master, outer_slave = pty.openpty()
        captured = bytearray()
        stop = threading.Event()

        def _drain() -> None:
            while not stop.is_set():
                r, _, _ = select.select([outer_master], [], [], 0.02)
                if r:
                    try:
                        chunk = os.read(outer_master, 4096)
                        if chunk:
                            captured.extend(chunk)
                    except OSError:
                        break

        t_read = threading.Thread(target=_drain, daemon=True)
        t_read.start()
        pin_ev = threading.Event()
        slave_f = os.fdopen(os.dup(outer_slave), "w", encoding="utf-8", buffering=1)
        ctrl = approval_handoff.HandoffController(
            stderr=slave_f,
            on_state_change=lambda snap, _ev: pin_ev.set() if snap.state == approval_handoff.HandoffState.AWAITING_PIN else None,
        )
        ctrl.dispatch(approval_handoff.PlanReady("test_key", "plan", ("ocean",)))
        res_box: dict[str, object] = {}

        def _run() -> None:
            res_box["out"] = approval_handoff.sign_plan_with_pty_handoff(
                [sys.executable, str(shim)],
                json.dumps({"ok": True}),
                ctrl,
                env={**os.environ, "TERM": "xterm-256color", "KS_DISABLE_DESKTOP_NOTIFY": "1"},
                stdin_fd=outer_slave,
                stderr_fd=outer_slave,
                pin_submit_debounce_s=0.05,
            )

        t_sign = threading.Thread(target=_run, daemon=True)
        t_sign.start()
        self.assertTrue(pin_ev.wait(timeout=15.0))
        os.write(outer_master, b"111111\r")
        # Wait for delayed rejection + "Try again:" prompt
        deadline = time.monotonic() + 15.0
        while b"Try again:" not in captured and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIn(b"Try again:", captured)
        os.write(outer_master, b"222222\r")
        t_sign.join(timeout=15.0)
        stop.set()
        t_read.join(timeout=5.0)
        slave_f.close()
        os.close(outer_slave)
        os.close(outer_master)

        self.assertEqual(res_box["out"], {"message": '{"ok": true}', "signature": "SIG2"})
        self.assertNotIn(b"111111", captured)
        self.assertNotIn(b"222222", captured)


class OperatorPlanDeduplicationTests(unittest.TestCase):
    def test_initial_statuses_skips_duplicate_status_rpc(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-dedup-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        repo = tmp / "repo"
        repo.mkdir()
        cdir = tmp / "ocean"
        (cdir / "etc/keystone").mkdir(parents=True)
        rev = "a" * 40
        (cdir / "etc/keystone/operator-fleet.json").write_text(
            json.dumps(
                {
                    "revision": rev,
                    "name": "ocean",
                    "fleet": "example/fleet",
                    "mode": "switch",
                    "enrollment": "b" * 64,
                    "datasets": {},
                }
            ),
            encoding="utf-8",
        )
        log: list[str] = []
        status_payload = {
            "name": "ocean",
            "mode": "switch",
            "enrollment": "b" * 64,
            "datasets": {},
            "current": "old",
            "staged": "old",
            "booted": "old",
            "fleet": "example/fleet",
            "protocol": "keystone-operator-os-v1",
            "deferred": True,
        }

        def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
            op = str(payload["op"])
            log.append(f"{op} {h}")
            if op in ("prepare", "probe"):
                return {**status_payload, "nonce": "n" * 64}
            if op == "verify":
                return {"verified": h, "pendingBuild": True}
            if op == "apply":
                return {"applied": h, "mode": "switch", "staged": str(cdir), "current": str(cdir)}
            raise AssertionError(f"unexpected op {op}")

        milestones: list[str] = []
        ctx = operator_plan.OperatorContext(
            repo_root=repo,
            fleet="example/fleet",
            revision=rev,
            local_host="workstation",
            hosts=("ocean",),
            targets={"ocean": operator_plan.HostTarget(mode="switch", os_needed=True)},
            operator_request=op_req,
            initial_statuses={"ocean": status_payload},
            select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_test",
            sign_plan=lambda _k, p: {"message": json.dumps(p, indent=2) + "\n", "signature": "sig"},
            digest_closure=lambda _p: "0" * 64,
            evaluate_closures=lambda _hs: {"ocean": str(cdir)},
            build_changed_fleet=lambda _hs: {"ocean": str(cdir)},
            build_host=lambda _h: str(cdir),
            copy_closure=lambda _h, _p, _off: None,
            clean_head=lambda _r, _rev, _o: True,
            local_signer_supports_deferred=lambda: True,
            on_approval_ready=lambda: log.append("on_approval_ready"),
            on_approval_verified=lambda: log.append("on_approval_verified"),
            on_milestone=milestones.append,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        rc = operator_plan.operator_update(ctx)
        self.assertEqual(rc, 0)
        self.assertNotIn("status ocean", log)
        self.assertLess(log.index("on_approval_ready"), log.index("verify ocean"))
        self.assertLess(log.index("verify ocean"), log.index("on_approval_verified"))
        self.assertLess(log.index("on_approval_verified"), log.index("apply ocean"))
        self.assertIn("approvalReady", milestones)
        self.assertIn("authHandoff", milestones)
        self.assertIn("signed", milestones)
        self.assertIn("approvalVerified", milestones)

    def test_check_auth_runs_approval_handoff_fsm_milestones(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-check-auth-fsm-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        repo.mkdir()
        rev = "a" * 40
        status_payload = {
            "name": "ocean",
            "mode": "switch",
            "enrollment": "b" * 64,
            "datasets": {},
            "current": "old",
            "staged": "old",
            "booted": "old",
            "fleet": "example/fleet",
            "protocol": "keystone-operator-os-v1",
            "deferred": True,
        }

        def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
            op = str(payload["op"])
            if op == "status":
                return dict(status_payload)
            if op in ("prepare", "probe"):
                return {**status_payload, "nonce": "n" * 64}
            if op == "check":
                return {"authenticated": h}
            raise AssertionError(f"unexpected op {op}")

        milestones: list[str] = []
        stderr = io.StringIO()
        ctx = operator_plan.OperatorContext(
            repo_root=repo,
            fleet="example/fleet",
            revision=rev,
            local_host="workstation",
            hosts=("ocean",),
            targets={"ocean": operator_plan.HostTarget(mode="switch", os_needed=True)},
            operator_request=op_req,
            select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_test",
            sign_plan=lambda _k, p: {"message": json.dumps(p, indent=2) + "\n", "signature": "sig"},
            digest_closure=lambda _p: "0" * 64,
            build_host=lambda _h: str(tmp / "unused"),
            copy_closure=lambda _h, _p, _off: None,
            clean_head=lambda _r, _rev, _o: True,
            check_auth=True,
            on_milestone=milestones.append,
            stdout=io.StringIO(),
            stderr=stderr,
        )
        rc = operator_plan.operator_update(ctx)
        self.assertEqual(rc, 0)
        self.assertIn("approvalReady", milestones)
        self.assertIn("signed", milestones)
        self.assertIn("approvalVerified", milestones)
        self.assertIn("Enter your YubiKey PIN, then touch the blinking key", stderr.getvalue())

    def test_deferred_apply_succeeds_only_on_remote_origin_advance_and_fails_closed_otherwise(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-deferred-advance-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        repo.mkdir()
        cdir = tmp / ("0" * 32 + "-nixos-system-ocean")
        (cdir / "etc/keystone").mkdir(parents=True)
        rev = "a" * 40
        (cdir / "etc/keystone/operator-fleet.json").write_text(
            json.dumps(
                {
                    "revision": rev,
                    "name": "ocean",
                    "fleet": "example/fleet",
                    "mode": "switch",
                    "enrollment": "b" * 64,
                    "datasets": {},
                }
            ) + "\n",
            encoding="utf-8",
        )
        status_payload = {
            "name": "ocean",
            "mode": "switch",
            "enrollment": "b" * 64,
            "datasets": {},
            "current": "old",
            "staged": "old",
            "booted": "old",
            "fleet": "example/fleet",
            "protocol": "keystone-operator-os-v1",
            "deferred": True,
        }

        def _run_with_post_build_reason(reason: str | None) -> tuple[int, list[str], str]:
            state = {"reason": None}
            ops_seen: list[str] = []

            def build_and_mutate(_hs: object) -> dict[str, str]:
                state["reason"] = reason
                return {"ocean": str(cdir)}

            def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
                op = str(payload["op"])
                ops_seen.append(op)
                if op in ("prepare", "probe"):
                    return {**status_payload, "nonce": "n" * 64}
                if op == "verify":
                    return {"verified": h, "pendingBuild": True}
                if op == "apply":
                    return {"applied": h, "mode": "switch", "staged": str(cdir), "current": str(cdir)}
                if op == "cancel":
                    return {"cancelled": h}
                raise AssertionError(f"unexpected op {op}")

            stderr = io.StringIO()
            ctx = operator_plan.OperatorContext(
                repo_root=repo,
                fleet="example/fleet",
                revision=rev,
                local_host="workstation",
                hosts=("ocean",),
                targets={"ocean": operator_plan.HostTarget(mode="switch", os_needed=True)},
                operator_request=op_req,
                initial_statuses={"ocean": status_payload},
                select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_test",
                sign_plan=lambda _k, p: {"message": json.dumps(p, indent=2) + "\n", "signature": "sig"},
                digest_closure=lambda _p: "0" * 64,
                evaluate_closures=lambda _hs: {"ocean": str(cdir)},
                build_changed_fleet=build_and_mutate,
                build_host=lambda _h: str(cdir),
                copy_closure=lambda _h, _p, _off: None,
                local_signer_supports_deferred=lambda: True,
                stdout=io.StringIO(),
                stderr=stderr,
            )
            with (
                patch.object(
                    operator_plan,
                    "check_clean_head",
                    side_effect=lambda *_a, **_kw: state["reason"] is None,
                ),
                patch.object(
                    operator_plan,
                    "diagnose_clean_head",
                    side_effect=lambda *_a, **_kw: state["reason"],
                ),
            ):
                rc = operator_plan.operator_update(ctx)
            return rc, ops_seen, stderr.getvalue()

        # 1. Remote origin/main advancing during the build proceeds with a note.
        rc, ops, err = _run_with_post_build_reason(
            f"origin/main advanced to bbbbbbbbbbbb (signed revision {rev[:12]})"
        )
        self.assertEqual(rc, 0)
        self.assertIn("apply", ops)
        self.assertNotIn("cancel", ops)
        self.assertIn("origin/main advanced to bbbbbbbbbbbb", err)
        self.assertIn("Applying approved revision", err)

        # 2. Dirty working tree or failed origin query still fails closed and cancels verified hosts.
        for blocking_reason in (
            "working tree has uncommitted changes",
            "failed to query origin/main",
        ):
            cancelled: list[str] = []

            def _run_blocking(reason: str) -> None:
                state = {"reason": None}

                def build_and_mutate(_hs: object) -> dict[str, str]:
                    state["reason"] = reason
                    return {"ocean": str(cdir)}

                def op_req(h: str, payload: dict[str, object]) -> dict[str, object]:
                    op = str(payload["op"])
                    if op in ("prepare", "probe"):
                        return {**status_payload, "nonce": "n" * 64}
                    if op == "verify":
                        return {"verified": h, "pendingBuild": True}
                    if op == "cancel":
                        cancelled.append(h)
                        return {"cancelled": h}
                    raise AssertionError(f"unexpected op {op}")

                ctx = operator_plan.OperatorContext(
                    repo_root=repo,
                    fleet="example/fleet",
                    revision=rev,
                    local_host="workstation",
                    hosts=("ocean",),
                    targets={"ocean": operator_plan.HostTarget(mode="switch", os_needed=True)},
                    operator_request=op_req,
                    initial_statuses={"ocean": status_payload},
                    select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_test",
                    sign_plan=lambda _k, p: {"message": json.dumps(p, indent=2) + "\n", "signature": "sig"},
                    digest_closure=lambda _p: "0" * 64,
                    evaluate_closures=lambda _hs: {"ocean": str(cdir)},
                    build_changed_fleet=build_and_mutate,
                    build_host=lambda _h: str(cdir),
                    copy_closure=lambda _h, _p, _off: None,
                    local_signer_supports_deferred=lambda: True,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )
                with (
                    patch.object(
                        operator_plan,
                        "check_clean_head",
                        side_effect=lambda *_a, **_kw: state["reason"] is None,
                    ),
                    patch.object(
                        operator_plan,
                        "diagnose_clean_head",
                        side_effect=lambda *_a, **_kw: state["reason"],
                    ),
                ):
                    operator_plan.operator_update(ctx)

            with self.assertRaises(operator_plan.OperatorPlanError) as cm:
                _run_blocking(blocking_reason)
            self.assertIn(blocking_reason, str(cm.exception))
            self.assertEqual(cancelled, ["ocean"])

    def test_diagnose_clean_head_distinguishes_fast_forward_from_rollback_and_force_push(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ks-clean-head-ancestry-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        origin = tmp / "origin.git"
        work = tmp / "work"
        peer = tmp / "peer"
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(cwd: Path, *args: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(cwd), *args],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            return res.stdout.strip()

        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True, env=env)
        git(work, "checkout", "-B", "main")
        (work / "f.txt").write_text("v1\n", encoding="utf-8")
        git(work, "add", "f.txt")
        git(work, "commit", "-m", "v1")
        rev1 = git(work, "rev-parse", "HEAD")
        (work / "f.txt").write_text("v2\n", encoding="utf-8")
        git(work, "add", "f.txt")
        git(work, "commit", "-m", "v2")
        rev2 = git(work, "rev-parse", "HEAD")
        git(work, "push", "-u", "origin", "main")

        # Clean match at rev2
        self.assertIsNone(operator_plan.diagnose_clean_head(work, rev2, offline=False))

        # Clone a peer repo to advance, roll back, and force-push origin/main
        subprocess.run(["git", "clone", str(origin), str(peer)], check=True, capture_output=True, env=env)

        # 1. Fast-forward advance on origin/main (rev2 IS ancestor of rev3)
        (peer / "f.txt").write_text("v3\n", encoding="utf-8")
        git(peer, "add", "f.txt")
        git(peer, "commit", "-m", "v3")
        rev3 = git(peer, "rev-parse", "HEAD")
        git(peer, "push", "origin", "main")
        reason_ff = operator_plan.diagnose_clean_head(work, rev2, offline=False)
        self.assertIsNotNone(reason_ff)
        assert reason_ff is not None
        self.assertTrue(reason_ff.startswith(f"origin/main advanced to {rev3[:12]}"))

        # An IDE or another shell may already have refreshed the tracking ref.
        git(work, "fetch", "origin")
        self.assertEqual(operator_plan.diagnose_clean_head(work, rev2, offline=False), reason_ff)
        (work / "f.txt").write_text("uncommitted\n", encoding="utf-8")
        self.assertEqual(
            operator_plan.diagnose_clean_head(work, rev2, offline=False),
            "working tree has uncommitted changes",
        )
        git(work, "restore", "f.txt")

        # 2. Rollback on origin/main to rev1 (rev2 is NOT ancestor of rev1)
        git(peer, "reset", "--hard", rev1)
        git(peer, "push", "--force", "origin", "main")
        reason_rb = operator_plan.diagnose_clean_head(work, rev2, offline=False)
        self.assertIsNotNone(reason_rb)
        assert reason_rb is not None
        self.assertIn("diverged or rolled back", reason_rb)
        self.assertFalse(reason_rb.startswith("origin/main advanced to "))

        # 3. Divergent force-push on origin/main (rev2 is NOT ancestor of rev_div)
        (peer / "f.txt").write_text("diverged\n", encoding="utf-8")
        git(peer, "add", "f.txt")
        git(peer, "commit", "-m", "diverged")
        git(peer, "push", "--force", "origin", "main")
        reason_div = operator_plan.diagnose_clean_head(work, rev2, offline=False)
        self.assertIsNotNone(reason_div)
        assert reason_div is not None
        self.assertIn("diverged or rolled back", reason_div)
        self.assertFalse(reason_div.startswith("origin/main advanced to "))

    def test_ssh_generation_probe_times_out_cleanly_for_nonresponsive_host(self) -> None:
        from types import SimpleNamespace
        from ks_cli import update

        runner = update.UpdateRunner.__new__(update.UpdateRunner)
        runner.local_host = "workstation"
        runner.hardware_key_ssh = False
        runner.signed_plan = True
        runner.cfg = SimpleNamespace(dry_run=True)  # type: ignore[assignment]
        runner._ssh_setup = lambda host: ("10.0.0.99", ["-o", "ConnectTimeout=10"])  # type: ignore[method-assign]

        # Dry-run returns "unknown" on timeout instead of hanging or exiting.
        with patch.object(
            update.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=15),
        ) as mock_run:
            self.assertEqual(runner._read_current_system("mercury"), "unknown")
            self.assertEqual(runner._read_staged_system("mercury"), "unknown")
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 15)

        # Live signed-plan run fails closed with exit(1) on timeout.
        runner.cfg = SimpleNamespace(dry_run=False)  # type: ignore[assignment]
        with (
            patch.object(
                update.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=15),
            ),
            self.assertRaises(SystemExit) as cm,
        ):
            runner._read_current_system("mercury")
        self.assertEqual(cm.exception.code, 1)

        # Interactive hardware-key SSH leaves subprocess timeout unbounded so a slow
        # PIN/touch prompt is never killed (ConnectTimeout=10 still bounds handshake).
        runner.hardware_key_ssh = True
        runner.signed_plan = False
        with patch.object(
            update.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["ssh"], 0, stdout="/nix/store/abc\n", stderr=""),
        ) as mock_hw:
            self.assertEqual(runner._read_current_system("mercury"), "/nix/store/abc")
            self.assertIsNone(mock_hw.call_args.kwargs.get("timeout"))
            self.assertEqual(runner._read_staged_system("mercury"), "/nix/store/abc")
            self.assertIsNone(mock_hw.call_args.kwargs.get("timeout"))


if __name__ == "__main__":
    unittest.main()
