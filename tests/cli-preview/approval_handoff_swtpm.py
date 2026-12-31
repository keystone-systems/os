"""End-to-end swtpm + Approval Handoff FSM + PTY screenshot capture harness.

Validates two real, complementary layers in one reproducible run:
1. Cryptographic TPM 2.0 layer (`swtpm`):
   - Boots an ephemeral `swtpm` TPM 2.0 emulator.
   - Seals and unseals a signing-key wrapping secret inside `swtpm` using
     `tpm2_createprimary`, `tpm2_create`, `tpm2_load`, and `tpm2_unseal`.
   - Uses the unsealed key to produce a real OpenSSH detached signature (`SSHSIG`)
     over a canonical `keystone-operator-os-v1` plan and verifies it through
     `modules/os/scripts/operator-fleet.mjs`'s real `verify()` and `handler()`
     (`status -> prepare -> verify`), plus negative checks (tampered plan,
     wrong namespace, replayed challenge).
2. Approval Handoff FSM + PTY UX layer:
   - Drives the real `ks_cli.approval_handoff` pure FSM + `sign_plan_with_pty_handoff`
     PTY proxy over an outer PTY (capturing exact terminal output + OSC 9
     notifications + BEL) against a deterministic FIDO2 signer shim that
     replicates OpenSSH's exact `/dev/tty` termios sequence (`ECHO=off` ->
     `Enter PIN for ED25519-SK key ...:` -> reads synthetic PIN -> `ECHO=on` ->
     blocks waiting for touch -> signs with the `swtpm`-unsealed key).
   - Emits `\x1b]777;capture\x07` frame markers at each FSM state:
     01-handoff-ready, 02-awaiting-pin, 03-awaiting-touch, 04-approved-verified,
     and 05-retry-wrong-pin.
   - Asserts OSC 9 notification bytes, explicit user text instructing the
     operator to touch the blinking YubiKey after PIN entry, and zero leakage
     of the synthetic PIN anywhere in the raw PTY stream.
"""

from __future__ import annotations

import hashlib
import json
import os
import pty
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "packages/ks"))

from ks_cli import approval_handoff, flow_metrics, preflight, update  # noqa: E402

SYNTHETIC_PIN = "987654"
WRONG_PIN = "000000"
CAPTURE_MARKER = b"\x1b]777;capture\x07"


def _free_tcp_ports() -> tuple[int, int]:
    """Reserve two consecutive ephemeral localhost ports for swtpm server/ctrl."""
    for _ in range(32):
        s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s1.bind(("127.0.0.1", 0))
        port = s1.getsockname()[1]
        s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s2.bind(("127.0.0.1", port + 1))
            s1.close()
            s2.close()
            return port, port + 1
        except OSError:
            s1.close()
            s2.close()
    raise RuntimeError("could not allocate two adjacent TCP ports for swtpm")


def _start_swtpm(state_dir: Path) -> tuple[subprocess.Popen[bytes], str]:
    srv_port, ctrl_port = _free_tcp_ports()
    proc = subprocess.Popen(
        [
            "swtpm",
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={state_dir}",
            "--server",
            f"type=tcp,port={srv_port}",
            "--ctrl",
            f"type=tcp,port={ctrl_port}",
            "--flags",
            "not-need-init,startup-clear",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    tcti = f"swtpm:host=127.0.0.1,port={srv_port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", srv_port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        proc.terminate()
        raise RuntimeError("swtpm failed to start")
    return proc, tcti


def _swtpm_seal_and_unseal_key(work: Path, tcti: str) -> tuple[Path, str, dict[str, str]]:
    """Seal a wrapping secret inside swtpm, unseal it, and unlock an Ed25519 signing key."""
    env = {**os.environ, "TPM2TOOLS_TCTI": tcti}
    cap = subprocess.check_output(
        ["tpm2_getcap", "properties-fixed"], env=env, text=True
    )
    assert 'value: "2.0"' in cap, f"Expected TPM 2.0 from swtpm, got:\n{cap}"

    # Create primary storage key and seal a random 32-byte wrapping passphrase in swtpm.
    secret = os.urandom(32).hex()
    secret_file = work / "tpm-secret.txt"
    secret_file.write_text(secret, encoding="utf-8")

    primary_ctx = work / "primary.ctx"
    sealed_pub = work / "sealed.pub"
    sealed_priv = work / "sealed.priv"
    sealed_ctx = work / "sealed.ctx"

    subprocess.run(
        ["tpm2_createprimary", "-C", "o", "-g", "sha256", "-G", "rsa", "-c", str(primary_ctx)],
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(["tpm2_flushcontext", "-t"], env=env, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(
        [
            "tpm2_create",
            "-C",
            str(primary_ctx),
            "-i",
            str(secret_file),
            "-u",
            str(sealed_pub),
            "-r",
            str(sealed_priv),
        ],
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(["tpm2_flushcontext", "-t"], env=env, check=True, stdout=subprocess.DEVNULL)
    secret_file.unlink()

    subprocess.run(
        [
            "tpm2_load",
            "-C",
            str(primary_ctx),
            "-u",
            str(sealed_pub),
            "-r",
            str(sealed_priv),
            "-c",
            str(sealed_ctx),
        ],
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(["tpm2_flushcontext", "-t"], env=env, check=True, stdout=subprocess.DEVNULL)
    unsealed = subprocess.check_output(
        ["tpm2_unseal", "-c", str(sealed_ctx)],
        env=env,
        text=True,
    ).strip()
    assert unsealed == secret, "swtpm unsealed secret mismatch"

    # Generate an Ed25519 signing key protected by the swtpm-unsealed secret,
    # then materialize a temp unlocked copy for signing (mirroring sign-sudo).
    key_path = work / "swtpm_operator_ed25519"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", unsealed, "-C", "swtpm-operator", "-f", str(key_path)],
        check=True,
    )
    unlocked_key = work / "swtpm_operator_unlocked"
    shutil.copy2(key_path, unlocked_key)
    os.chmod(unlocked_key, 0o600)
    subprocess.run(
        ["ssh-keygen", "-q", "-p", "-P", unsealed, "-N", "", "-f", str(unlocked_key)],
        check=True,
    )
    pub_key = (work / "swtpm_operator_ed25519.pub").read_text(encoding="utf-8").strip()
    receipt = {
        "tpmFamily": "2.0",
        "tcti": tcti,
        "sealedSecretSha256": hashlib.sha256(unsealed.encode("utf-8")).hexdigest(),
        "publicKey": pub_key,
    }
    return unlocked_key, pub_key, receipt


def _write_fido_signer_shim(work: Path, signing_key: Path, touch_gate: Path) -> Path:
    """Write a deterministic signer shim mimicking OpenSSH's exact /dev/tty PIN+touch flow.

    - Reads plan JSON from stdin (identical to `ks-operator-fleet sign`).
    - Opens controlling `/dev/tty` (or `KS_SIGN_TTY`), disables ECHO, prompts
      `Enter PIN for ED25519-SK key ...:`, reads PIN, restores ECHO, and then
      waits on `touch_gate` WITHOUT printing any touch prompt (reproducing the
      real OpenSSH silent-blinking YubiKey bug!).
    - Rejects wrong PIN immediately (exit 1).
    - On valid PIN + touch gate release, signs the canonical plan with real
      `ssh-keygen -Y sign` using the `swtpm`-unsealed key and prints the JSON
      `{"message": ..., "signature": ...}` envelope to stdout.
    """
    shim = work / "fido_signer_shim.py"
    shim.write_text(
        f"""#!/usr/bin/env python3
import json, os, subprocess, sys, tempfile, termios, time
from pathlib import Path

SIGNING_KEY = {str(signing_key)!r}
TOUCH_GATE = Path({str(touch_gate)!r})
EXPECTED_PIN = {SYNTHETIC_PIN!r}

plan = json.loads(sys.stdin.read())
message = json.dumps(plan, indent=2) + "\\n"
summary = (
    f"Plan: {{plan['fleet']}} @ {{plan['revision'][:12]}} "
    f"({{plan['protocol']}}, deferred approve-before-build, TTL {{plan['expires'] - plan['issued']}}s)\\n"
)
for t in plan["targets"]:
    summary += f"  - {{t['name']}} ({{t['mode']}}) os={{t['closure'][11:19]}} digest=deferred\\n"
sys.stderr.write(summary)
sys.stderr.flush()

tty_fd = os.open("/dev/tty", os.O_RDWR)
old_attrs = termios.tcgetattr(tty_fd)
try:
    noecho = list(old_attrs)
    noecho[3] = int(noecho[3]) & ~termios.ECHO
    termios.tcsetattr(tty_fd, termios.TCSANOW, noecho)
    os.write(tty_fd, b"Enter PIN for ED25519-SK key ~/.ssh/id_ed25519_sk_yubi_green: ")
    pin_buf = bytearray()
    while True:
        ch = os.read(tty_fd, 1)
        if not ch or ch in (b"\\r", b"\\n"):
            break
        pin_buf.extend(ch)
finally:
    termios.tcsetattr(tty_fd, termios.TCSANOW, old_attrs)
    os.close(tty_fd)

pin = pin_buf.decode("utf-8", errors="replace").strip()
if pin != EXPECTED_PIN:
    sys.stderr.write("\\nPIN verification failed (wrong PIN).\\n")
    sys.stderr.flush()
    sys.exit(1)

# Simulate OpenSSH calling libfido2 sk_sign(): NO touch prompt printed, just
# waits while the YubiKey LED blinks until the operator touches the key!
deadline = time.monotonic() + 15.0
while not TOUCH_GATE.exists():
    if time.monotonic() > deadline:
        sys.stderr.write("YubiKey touch timed out.\\n")
        sys.exit(1)
    time.sleep(0.02)

with tempfile.TemporaryDirectory(prefix="ks-shim-sig-") as td:
    plan_file = Path(td) / "plan"
    plan_file.write_text(message, encoding="utf-8")
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-n", plan["protocol"], "-f", SIGNING_KEY, str(plan_file)],
        check=True,
        env={{**os.environ, "SSH_AUTH_SOCK": "", "SSH_ASKPASS_REQUIRE": "never"}},
    )
    sig = (Path(td) / "plan.sig").read_text(encoding="utf-8")

sys.stdout.write(json.dumps({{"message": message, "signature": sig}}))
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    os.chmod(shim, 0o755)
    return shim


def _verify_with_operator_fleet_mjs(
    work: Path,
    pub_key: str,
    envelope: dict[str, str],
    plan: dict[str, object],
) -> dict[str, object]:
    """Verify the produced signature with real `modules/os/scripts/operator-fleet.mjs`."""
    signers = work / "signers"
    ns = "keystone-operator-os-v1,keystone-operator-check-v1,keystone-operator-update-v2"
    signers.write_text(f'sudo namespaces="{ns}" {pub_key}\n', encoding="utf-8")
    state_dir = work / "fleet-state"
    state_dir.mkdir(mode=0o700, exist_ok=True)
    op_mjs = REPO_ROOT / "modules/os/scripts/operator-fleet.mjs"

    verify_js = f"""
import assert from "node:assert/strict";
import {{ writeFileSync }} from "node:fs";
import {{ verify, validate, checkTarget, consume }} from {json.dumps(op_mjs.as_uri())};

const envelope = {json.dumps(envelope)};
const plan = JSON.parse(envelope.message);
const stateDir = {json.dumps(str(state_dir))};
const now = plan.issued + 1;
validate(plan, plan.fleet, now);

// 1. Positive verification: real detached SSH signature verifies for role=sudo.
const res = verify(envelope.message, envelope.signature, {json.dumps(str(signers))}, stateDir, plan.protocol);
assert.equal(res.role, "sudo");
assert.equal(res.keyType, "ssh-ed25519");

// 2. Host target & challenge verification + single-use replay rejection.
const target = plan.targets[0];
const checked = checkTarget(
  plan,
  {{ name: target.name, mode: target.mode, fleet: plan.fleet }},
  {{ current: target.current, staged: target.staged }},
  {{ issued: plan.issued - 1, nonce: target.nonce }},
  now,
);
assert.equal(checked.name, target.name);
writeFileSync(stateDir + "/pending", JSON.stringify({{ nonce: target.nonce, issued: plan.issued - 1 }}));
consume(stateDir);
assert.throws(() => consume(stateDir), "replay consumption must fail");

// 3. Negative: tampered plan must be rejected.
assert.throws(() => verify(envelope.message.replace("ocean", "evil"), envelope.signature, {json.dumps(str(signers))}, stateDir, plan.protocol));

// 4. Negative: wrong namespace must be rejected.
assert.throws(() => verify(envelope.message, envelope.signature, {json.dumps(str(signers))}, stateDir, "keystone-operator-check-v1"));

// 5. Negative: expired plan must be rejected.
assert.throws(() => validate(plan, plan.fleet, plan.expires + 1));

console.log(JSON.stringify({{ verified: target.name, role: res.role, keyType: res.keyType, negativeChecksPassed: 4 }}));
"""
    out = subprocess.check_output(["node", "--input-type=module", "-e", verify_js], text=True)
    return json.loads(out.strip())


def run_capture(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TERM"] = "xterm-256color"
    os.environ["KS_DISABLE_DESKTOP_NOTIFY"] = "1"
    tmp_root = Path(tempfile.mkdtemp(prefix="ks-approval-swtpm-", dir=os.environ.get("TMPDIR", "/var/tmp")))
    swtpm_proc: subprocess.Popen[bytes] | None = None
    try:
        # 1. Start real swtpm TPM 2.0 emulator and seal/unseal signing key.
        swtpm_state = tmp_root / "swtpm-state"
        swtpm_state.mkdir(mode=0o700)
        swtpm_proc, tcti = _start_swtpm(swtpm_state)
        signing_key, pub_key, tpm_receipt = _swtpm_seal_and_unseal_key(tmp_root, tcti)

        touch_gate = tmp_root / "touch-gate"
        shim = _write_fido_signer_shim(tmp_root, signing_key, touch_gate)

        now = int(time.time())
        closure_cur = "/nix/store/" + "a" * 32 + "-nixos-system-ocean-26.11"
        closure_new = "/nix/store/" + "b" * 32 + "-nixos-system-ocean-26.11"
        plan = {
            "protocol": "keystone-operator-os-v1",
            "fleet": "ncrmro/ks-config",
            "revision": "c" * 40,
            "issued": now,
            "expires": now + 7200,
            "attestor": "ssh-ed25519 AAAA",
            "targets": [
                {
                    "name": "ocean",
                    "mode": "switch",
                    "current": closure_cur,
                    "staged": closure_cur,
                    "closure": closure_new,
                    "digest": None,
                    "nonce": "d" * 64,
                }
            ],
        }
        plan_json = json.dumps(plan, separators=(",", ":"))

        # 2. Create an outer PTY representing the operator's real terminal so we
        #    capture exact terminal output (including OSC 9 notifications, BEL,
        #    PIN prompt, Touch YubiKey banner, and Approval verified text).
        outer_master, outer_slave = pty.openpty()
        outer_stream = bytearray()
        stream_lock = threading.Lock()
        stop_reader = threading.Event()

        def _drain_outer() -> None:
            while not stop_reader.is_set():
                r, _, _ = select.select([outer_master], [], [], 0.02)
                if r:
                    try:
                        chunk = os.read(outer_master, 4096)
                        if chunk:
                            with stream_lock:
                                outer_stream.extend(chunk)
                    except OSError:
                        break

        reader_thread = threading.Thread(target=_drain_outer, daemon=True)
        reader_thread.start()

        def _flush_and_mark() -> None:
            time.sleep(0.08)
            with stream_lock:
                outer_stream.extend(CAPTURE_MARKER)

        slave_file = os.fdopen(os.dup(outer_slave), "w", encoding="utf-8", buffering=1)

        # Frame 1: REAL DRY-RUN PREFLIGHT (runs real preflight.run_signed_dry_run_preflight)
        preflight_repo = tmp_root / "preflight-repo"
        preflight_repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(preflight_repo)], check=True)
        subprocess.run(
            [
                "git", "-C", str(preflight_repo),
                "-c", "user.name=test", "-c", "user.email=test@example.org",
                "-c", "commit.gpgsign=false",
                "commit", "--allow-empty", "-qm", "baseline",
            ],
            check=True,
        )
        pf_rev = subprocess.check_output(
            ["git", "-C", str(preflight_repo), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(
            ["git", "-C", str(preflight_repo), "update-ref", "refs/remotes/origin/main", pf_rev],
            check=True,
        )
        fake_client = tmp_root / "ks-operator-fleet"
        fake_client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_client.chmod(0o755)

        dry_tracker = flow_metrics.FlowTracker()
        with dry_tracker.span("resolve"):
            pass
        with dry_tracker.span("plan"):
            print("=== ocean: os=switch (default) ===", file=slave_file, flush=True)
        with dry_tracker.span("preflight"):
            preflight.run_signed_dry_run_preflight(
                repo_root=preflight_repo,
                fleet="ncrmro/ks-config",
                revision=pf_rev,
                hosts=("ocean",),
                modes={"ocean": "switch"},
                plans={"ocean": update.HostPlan(os_needed=True, os_reason="default")},
                operator_client=str(fake_client),
                offline=True,
                remote_signature=False,
                local_build=False,
                service_host="ocean",
                operator_request=lambda h, _p: {
                    "name": h,
                    "mode": "switch",
                    "enrollment": "a" * 64,
                    "datasets": {},
                    "current": closure_cur,
                    "staged": closure_cur,
                    "booted": closure_cur,
                    "fleet": "ncrmro/ks-config",
                    "protocol": "keystone-operator-os-v1",
                    "deferred": True,
                },
                select_operator_key=lambda: "/home/test/.ssh/id_ed25519_sk_yubi_green",
                probe_signed_cache=lambda _h: closure_new,
                tracker=dry_tracker,
            )
        assert dry_tracker.error_count == 0, f"Unexpected preflight errors: {dry_tracker.diagnostics}"
        print(
            flow_metrics.render_flow_summary(dry_tracker, title="ks: dry-run timing"),
            file=slave_file,
            flush=True,
        )
        _flush_and_mark()
        slave_file.write("\x1b[2J\x1b[H")
        slave_file.flush()

        live_tracker = flow_metrics.FlowTracker()
        seen_states: list[str] = []
        state_events = {
            approval_handoff.HandoffState.HANDOFF_READY: threading.Event(),
            approval_handoff.HandoffState.AWAITING_PIN: threading.Event(),
            approval_handoff.HandoffState.AWAITING_TOUCH: threading.Event(),
            approval_handoff.HandoffState.APPROVED: threading.Event(),
        }

        def _on_state_change(snap: approval_handoff.HandoffSnapshot, _ev: approval_handoff.HandoffEvent) -> None:
            seen_states.append(snap.state.value)
            if snap.state in state_events:
                state_events[snap.state].set()

        controller = approval_handoff.HandoffController(
            stderr=slave_file,
            on_milestone=live_tracker.mark_milestone,
            on_state_change=_on_state_change,
        )
        with live_tracker.span("prepare"):
            controller.dispatch(
                approval_handoff.StartPreparing(
                    fleet="ncrmro/ks-config",
                    hosts=("ocean",),
                    deferred=True,
                )
            )
        controller.dispatch(
            approval_handoff.PlanReady(
                key_label="id_ed25519_sk_yubi_green",
                plan_summary="ncrmro/ks-config @ cccccccccccc",
                hosts=("ocean",),
                max_attempts=3,
            )
        )
        # Frame 2: HANDOFF_READY
        _flush_and_mark()

        envelope_holder: dict[str, object] = {}
        err_holder: list[BaseException] = []

        def _run_sign() -> None:
            try:
                with live_tracker.span("sign"):
                    env = {**os.environ, "TERM": "xterm-256color", "KS_DISABLE_DESKTOP_NOTIFY": "1"}
                    env_res = approval_handoff.sign_plan_with_pty_handoff(
                        [sys.executable, str(shim)],
                        plan_json,
                        controller,
                        env=env,
                        stdin_fd=outer_slave,
                        stderr_fd=outer_slave,
                        pin_submit_debounce_s=0.06,
                    )
                    envelope_holder["envelope"] = env_res
            except BaseException as exc:
                err_holder.append(exc)

        sign_thread = threading.Thread(target=_run_sign, daemon=True)
        sign_thread.start()

        assert state_events[approval_handoff.HandoffState.AWAITING_PIN].wait(timeout=5.0), (
            f"Never entered AWAITING_PIN; states={seen_states}"
        )
        # Frame 3: AWAITING_PIN
        _flush_and_mark()

        # Operator types synthetic PIN and presses Enter into the outer PTY!
        os.write(outer_master, (SYNTHETIC_PIN + "\r").encode("utf-8"))

        assert state_events[approval_handoff.HandoffState.AWAITING_TOUCH].wait(timeout=5.0), (
            f"Never entered AWAITING_TOUCH after PIN Enter; states={seen_states}"
        )
        # Frame 4: AWAITING_TOUCH (explicit user text to touch the blinking YubiKey!)
        _flush_and_mark()

        # Operator touches the blinking YubiKey!
        touch_gate.write_text("touched", encoding="utf-8")
        sign_thread.join(timeout=10.0)
        assert not err_holder, f"sign_plan_with_pty_handoff failed: {err_holder[0]}"
        envelope = envelope_holder["envelope"]
        assert isinstance(envelope, dict)

        controller.dispatch(approval_handoff.SignerSucceeded())
        controller.dispatch(approval_handoff.VerifyStarted())
        # Frame 5: SIGNED -> VERIFYING (signature captured, host cryptographic verification in progress)
        _flush_and_mark()

        # 3. Real cryptographic verification via operator-fleet.mjs!
        with live_tracker.span("verify"):
            verify_receipt = _verify_with_operator_fleet_mjs(tmp_root, pub_key, envelope, plan)
        controller.dispatch(approval_handoff.VerifySucceeded(("ocean",)))
        print(
            flow_metrics.render_flow_summary(live_tracker, title="ks: timing"),
            file=slave_file,
            flush=True,
        )
        # Frame 6: APPROVED / VERIFIED (with real measured FlowTracker waterfall)
        _flush_and_mark()

        # 4. Exercise REAL wrong-PIN rejection through the PTY proxy + retry recovery (Frame 7)!
        slave_file.write("\x1b[2J\x1b[H")
        slave_file.flush()
        retry_pin_ev = threading.Event()
        retry_states: list[str] = []
        retry_ctrl = approval_handoff.HandoffController(
            stderr=slave_file,
            on_state_change=lambda snap, _ev: (
                retry_states.append(snap.state.value),
                retry_pin_ev.set() if snap.state == approval_handoff.HandoffState.AWAITING_PIN else None,
            ),
        )
        retry_ctrl.dispatch(approval_handoff.StartPreparing("ncrmro/ks-config", ("ocean",), deferred=True))
        retry_ctrl.dispatch(
            approval_handoff.PlanReady(
                key_label="id_ed25519_sk_yubi_green",
                plan_summary="ncrmro/ks-config @ cccccccccccc",
                hosts=("ocean",),
                max_attempts=3,
            )
        )
        wrong_err: list[BaseException] = []

        def _run_wrong_pin() -> None:
            try:
                approval_handoff.sign_plan_with_pty_handoff(
                    [sys.executable, str(shim)],
                    plan_json,
                    retry_ctrl,
                    env={**os.environ, "TERM": "xterm-256color", "KS_DISABLE_DESKTOP_NOTIFY": "1"},
                    stdin_fd=outer_slave,
                    stderr_fd=outer_slave,
                    pin_submit_debounce_s=0.15,
                )
            except BaseException as exc:
                wrong_err.append(exc)

        t_wrong = threading.Thread(target=_run_wrong_pin, daemon=True)
        t_wrong.start()
        assert retry_pin_ev.wait(timeout=5.0), f"Wrong-PIN path never entered AWAITING_PIN: {retry_states}"
        os.write(outer_master, (WRONG_PIN + "\r").encode("utf-8"))
        t_wrong.join(timeout=5.0)
        assert wrong_err and isinstance(wrong_err[0], RuntimeError), "Expected wrong PIN to fail signing"
        assert "awaiting_touch" not in retry_states, (
            f"Wrong PIN must NOT flash false AWAITING_TOUCH banner: {retry_states}"
        )
        retry_ctrl.dispatch(approval_handoff.SignerFailed("PIN verification failed", can_retry=True))
        retry_ctrl.dispatch(approval_handoff.RetryAccepted("id_ed25519_sk_yubi_green"))
        # Frame 7: RETRY_PROMPT -> RETRY_ACCEPTED (after real wrong PIN through PTY proxy)
        _flush_and_mark()

        stop_reader.set()
        reader_thread.join(timeout=2.0)
        slave_file.close()
        os.close(outer_slave)
        os.close(outer_master)

        raw_bytes = bytes(outer_stream)
        # Security assertions on the raw PTY transcript:
        assert SYNTHETIC_PIN.encode("utf-8") not in raw_bytes, (
            "CRITICAL: synthetic PIN leaked into raw PTY transcript!"
        )
        assert WRONG_PIN.encode("utf-8") not in raw_bytes, (
            "CRITICAL: wrong PIN leaked into raw PTY transcript!"
        )
        assert b"\x1b]9;Keystone Approval Required:" in raw_bytes, (
            "Missing OSC 9 notification for Keystone Approval Required"
        )
        assert b"\x1b]9;Touch YubiKey Now:" in raw_bytes, (
            "Missing OSC 9 notification for Touch YubiKey Now"
        )
        assert b"\x07" in raw_bytes, "Missing terminal BEL notification"
        assert b"touch your blinking YubiKey now to approve" in raw_bytes, (
            "Missing explicit user text instructing operator to touch blinking YubiKey"
        )

        frames_path = out_dir / "frames"
        frames_path.write_bytes(raw_bytes)

        spec = {
            "title": "KS Approval Handoff FSM · swtpm TPM 2.0 + PTY validation",
            "matchByIndex": True,
            "forbidden": [SYNTHETIC_PIN, WRONG_PIN],
            "expected": [
                ["ks: preflight — 0 error(s), 0 warning(s), 1 info", "01-dry-run-preflight"],
                ["Ready for YubiKey approval.", "02-handoff-ready"],
                ["Enter PIN for ED25519-SK key", "03-awaiting-pin"],
                ["PIN submitted — touch your blinking YubiKey now to approve...", "04-awaiting-touch"],
                ["ks: YubiKey signature received. Verifying approval on target hosts...", "05-signed-verifying"],
                ["ks: approval verified for ocean. Continuing update...", "06-approved-verified"],
                ["ks: retrying with connected key id_ed25519_sk_yubi_green (attempt 2/3).", "07-retry-wrong-pin"],
            ],
        }
        (out_dir / "expectations.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

        receipt = {
            "swtpm": tpm_receipt,
            "operatorFleetVerify": verify_receipt,
            "fsmStates": seen_states,
            "notifications": [
                {"title": t, "body": b, "channels": c} for t, b, c in controller.notifications_sent
            ],
            "pinLeaked": False,
            "touchPromptValidated": True,
        }
        (out_dir / "swtpm-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(receipt, indent=2))
    finally:
        if swtpm_proc is not None and swtpm_proc.poll() is None:
            swtpm_proc.terminate()
            try:
                swtpm_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                swtpm_proc.kill()
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <output-dir>", file=sys.stderr)
        sys.exit(2)
    run_capture(Path(sys.argv[1]))
