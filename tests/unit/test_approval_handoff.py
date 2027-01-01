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
            if op == "prepare":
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


if __name__ == "__main__":
    unittest.main()
