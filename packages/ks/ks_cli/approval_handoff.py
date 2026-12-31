"""Pure Approval Handoff finite state machine and transparent PTY driver.

Models the operator approval lifecycle for `ks update` as an explicit,
deterministic state machine:

    IDLE -> PREPARING -> HANDOFF_READY -> AWAITING_PIN -> AWAITING_TOUCH
      -> SIGNED -> VERIFYING -> APPROVED

With explicit recovery/terminal branches:
- PIN-less keys: HANDOFF_READY -> AWAITING_TOUCH
- Wrong PIN / touch timeout: AWAITING_PIN | AWAITING_TOUCH -> RETRY_PROMPT
  -> HANDOFF_READY (on retry) | CANCELLED (on decline) | FAILED (exhausted)
- Cancellation / expiry: any active state -> CANCELLED | EXPIRED

Security invariants:
- The PTY driver NEVER stores, logs, or echoes PIN bytes. Raw stdin bytes are
  forwarded straight to the PTY master fd while `ssh-keygen` owns `/dev/tty`.
- The PIN -> Touch transition is UX guidance only; cryptographic approval is
  never established until host-side `verify` succeeds (`VerifySucceeded`).
- Desktop/terminal notifications are best-effort and never block or fail
  headless/SSH/NAS environments.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, TextIO


class HandoffState(str, Enum):
    IDLE = "idle"
    PREPARING = "preparing"
    HANDOFF_READY = "handoff_ready"
    AWAITING_PIN = "awaiting_pin"
    AWAITING_TOUCH = "awaiting_touch"
    SIGNED = "signed"
    VERIFYING = "verifying"
    APPROVED = "approved"
    RETRY_PROMPT = "retry_prompt"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


TERMINAL_STATES = frozenset(
    {
        HandoffState.APPROVED,
        HandoffState.CANCELLED,
        HandoffState.FAILED,
        HandoffState.EXPIRED,
    }
)


class InvalidTransitionError(RuntimeError):
    """Raised when an event is illegal for the current Approval Handoff state."""


# --- Events ---


@dataclass(frozen=True, slots=True)
class StartPreparing:
    fleet: str
    hosts: tuple[str, ...]
    deferred: bool = False


@dataclass(frozen=True, slots=True)
class PlanReady:
    key_label: str
    plan_summary: str
    hosts: tuple[str, ...]
    max_attempts: int = 3


@dataclass(frozen=True, slots=True)
class PinPromptDetected:
    prompt_text: str = ""


@dataclass(frozen=True, slots=True)
class PinSubmitted:
    pass


@dataclass(frozen=True, slots=True)
class PresencePromptDetected:
    prompt_text: str = ""


@dataclass(frozen=True, slots=True)
class SignerSucceeded:
    pass


@dataclass(frozen=True, slots=True)
class SignerFailed:
    reason: str
    can_retry: bool = True


@dataclass(frozen=True, slots=True)
class RetryAccepted:
    key_label: str | None = None


@dataclass(frozen=True, slots=True)
class RetryDeclined:
    pass


@dataclass(frozen=True, slots=True)
class VerifyStarted:
    pass


@dataclass(frozen=True, slots=True)
class VerifySucceeded:
    verified_hosts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifyFailed:
    reason: str


@dataclass(frozen=True, slots=True)
class Cancelled:
    reason: str = "cancelled by operator"


@dataclass(frozen=True, slots=True)
class Expired:
    reason: str = "approval challenge expired"


HandoffEvent = (
    StartPreparing
    | PlanReady
    | PinPromptDetected
    | PinSubmitted
    | PresencePromptDetected
    | SignerSucceeded
    | SignerFailed
    | RetryAccepted
    | RetryDeclined
    | VerifyStarted
    | VerifySucceeded
    | VerifyFailed
    | Cancelled
    | Expired
)


# --- Declarative Side Effects ---


@dataclass(frozen=True, slots=True)
class NotifyOperator:
    title: str
    body: str
    urgency: str = "normal"
    bell: bool = True


@dataclass(frozen=True, slots=True)
class EmitLine:
    text: str


@dataclass(frozen=True, slots=True)
class RecordMilestone:
    name: str


HandoffEffect = NotifyOperator | EmitLine | RecordMilestone


# --- State Snapshot & Pure Reducer ---


@dataclass(frozen=True, slots=True)
class TransitionRecord:
    from_state: HandoffState
    event: str
    to_state: HandoffState


@dataclass(frozen=True, slots=True)
class HandoffSnapshot:
    state: HandoffState = HandoffState.IDLE
    fleet: str = ""
    hosts: tuple[str, ...] = ()
    deferred: bool = False
    key_label: str = ""
    plan_summary: str = ""
    attempt: int = 0
    max_attempts: int = 3
    last_error: str = ""
    history: tuple[TransitionRecord, ...] = field(default_factory=tuple)


def _advance(
    snap: HandoffSnapshot,
    event: HandoffEvent,
    next_state: HandoffState,
    **updates: Any,
) -> HandoffSnapshot:
    rec = TransitionRecord(
        from_state=snap.state,
        event=type(event).__name__,
        to_state=next_state,
    )
    return replace(
        snap,
        state=next_state,
        history=(*snap.history, rec),
        **updates,
    )


def transition(
    snap: HandoffSnapshot,
    event: HandoffEvent,
) -> tuple[HandoffSnapshot, tuple[HandoffEffect, ...]]:
    """Pure FSM reducer: (snapshot, event) -> (next_snapshot, effects)."""
    st = snap.state

    if isinstance(event, Cancelled):
        if st in TERMINAL_STATES:
            raise InvalidTransitionError(f"cannot cancel from terminal state {st.value}")
        nxt = _advance(snap, event, HandoffState.CANCELLED, last_error=event.reason)
        return nxt, (EmitLine(f"ks: approval cancelled ({event.reason})."),)

    if isinstance(event, Expired):
        if st in TERMINAL_STATES:
            raise InvalidTransitionError(f"cannot expire from terminal state {st.value}")
        nxt = _advance(snap, event, HandoffState.EXPIRED, last_error=event.reason)
        return nxt, (EmitLine(f"ks: approval expired ({event.reason})."),)

    if isinstance(event, StartPreparing):
        if st != HandoffState.IDLE:
            raise InvalidTransitionError(f"StartPreparing invalid in state {st.value}")
        nxt = _advance(
            snap,
            event,
            HandoffState.PREPARING,
            fleet=event.fleet,
            hosts=event.hosts,
            deferred=event.deferred,
        )
        return nxt, ()

    if isinstance(event, PlanReady):
        if st not in (HandoffState.IDLE, HandoffState.PREPARING):
            raise InvalidTransitionError(f"PlanReady invalid in state {st.value}")
        host_list = ", ".join(event.hosts) if event.hosts else snap.fleet
        nxt = _advance(
            snap,
            event,
            HandoffState.HANDOFF_READY,
            key_label=event.key_label,
            plan_summary=event.plan_summary,
            hosts=event.hosts or snap.hosts,
            attempt=1,
            max_attempts=max(1, event.max_attempts),
            last_error="",
        )
        effects: tuple[HandoffEffect, ...] = (
            RecordMilestone("approvalReady"),
            NotifyOperator(
                title="Keystone Approval Required",
                body=f"Enter YubiKey PIN and touch to approve update for {host_list}",
                urgency="critical",
                bell=True,
            ),
            EmitLine("Ready for YubiKey approval."),
            EmitLine(
                "Review storage, backup coverage and rollback before signing. "
                "Unverified effects require manual review."
            ),
            EmitLine(
                f"ks: using connected key {event.key_label}. "
                "Enter your YubiKey PIN, then touch the blinking key."
            ),
            RecordMilestone("authHandoff"),
        )
        return nxt, effects

    if isinstance(event, PinPromptDetected):
        if st == HandoffState.AWAITING_PIN:
            return snap, ()
        if st not in (HandoffState.HANDOFF_READY, HandoffState.AWAITING_TOUCH):
            raise InvalidTransitionError(f"PinPromptDetected invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.AWAITING_PIN)
        return nxt, ()

    if isinstance(event, PinSubmitted):
        if st == HandoffState.AWAITING_TOUCH:
            return snap, ()
        if st != HandoffState.AWAITING_PIN:
            raise InvalidTransitionError(f"PinSubmitted invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.AWAITING_TOUCH)
        return nxt, (
            NotifyOperator(
                title="Touch YubiKey Now",
                body="PIN submitted — touch your blinking YubiKey to approve",
                urgency="critical",
                bell=True,
            ),
            EmitLine(">>> PIN submitted — touch your blinking YubiKey now to approve..."),
        )

    if isinstance(event, PresencePromptDetected):
        if st == HandoffState.AWAITING_TOUCH:
            return snap, ()
        if st not in (HandoffState.HANDOFF_READY, HandoffState.AWAITING_PIN):
            raise InvalidTransitionError(
                f"PresencePromptDetected invalid in state {st.value}"
            )
        nxt = _advance(snap, event, HandoffState.AWAITING_TOUCH)
        return nxt, (
            NotifyOperator(
                title="Touch YubiKey Now",
                body="Touch your blinking YubiKey now to approve",
                urgency="critical",
                bell=True,
            ),
            EmitLine(">>> Touch your blinking YubiKey now to approve..."),
        )

    if isinstance(event, SignerSucceeded):
        if st not in (
            HandoffState.HANDOFF_READY,
            HandoffState.AWAITING_PIN,
            HandoffState.AWAITING_TOUCH,
        ):
            raise InvalidTransitionError(f"SignerSucceeded invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.SIGNED, last_error="")
        return nxt, (
            RecordMilestone("signed"),
            EmitLine("ks: YubiKey signature received. Verifying approval on target hosts..."),
        )

    if isinstance(event, SignerFailed):
        if st not in (
            HandoffState.HANDOFF_READY,
            HandoffState.AWAITING_PIN,
            HandoffState.AWAITING_TOUCH,
        ):
            raise InvalidTransitionError(f"SignerFailed invalid in state {st.value}")
        if event.can_retry and snap.attempt < snap.max_attempts:
            nxt = _advance(snap, event, HandoffState.RETRY_PROMPT, last_error=event.reason)
            return nxt, (
                EmitLine(
                    f"ks: YubiKey signing failed ({event.reason}). "
                    f"Attempt {snap.attempt}/{snap.max_attempts}."
                ),
            )
        nxt = _advance(snap, event, HandoffState.FAILED, last_error=event.reason)
        return nxt, (EmitLine(f"ks: YubiKey signing failed ({event.reason})."),)

    if isinstance(event, RetryAccepted):
        if st != HandoffState.RETRY_PROMPT:
            raise InvalidTransitionError(f"RetryAccepted invalid in state {st.value}")
        key_label = event.key_label or snap.key_label
        nxt = _advance(
            snap,
            event,
            HandoffState.HANDOFF_READY,
            key_label=key_label,
            attempt=snap.attempt + 1,
            last_error="",
        )
        return nxt, (
            EmitLine(
                f"ks: retrying with connected key {key_label} "
                f"(attempt {nxt.attempt}/{nxt.max_attempts}). "
                "Enter your YubiKey PIN, then touch the blinking key."
            ),
        )

    if isinstance(event, RetryDeclined):
        if st != HandoffState.RETRY_PROMPT:
            raise InvalidTransitionError(f"RetryDeclined invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.CANCELLED, last_error="retry declined")
        return nxt, (EmitLine("ks: approval cancelled by operator."),)

    if isinstance(event, VerifyStarted):
        if st != HandoffState.SIGNED:
            raise InvalidTransitionError(f"VerifyStarted invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.VERIFYING)
        return nxt, ()

    if isinstance(event, VerifySucceeded):
        if st not in (HandoffState.SIGNED, HandoffState.VERIFYING):
            raise InvalidTransitionError(f"VerifySucceeded invalid in state {st.value}")
        host_list = ", ".join(event.verified_hosts) if event.verified_hosts else snap.fleet
        nxt = _advance(snap, event, HandoffState.APPROVED)
        return nxt, (
            RecordMilestone("approvalVerified"),
            EmitLine(f"ks: approval verified for {host_list}. Continuing update..."),
        )

    if isinstance(event, VerifyFailed):
        if st not in (HandoffState.SIGNED, HandoffState.VERIFYING):
            raise InvalidTransitionError(f"VerifyFailed invalid in state {st.value}")
        nxt = _advance(snap, event, HandoffState.FAILED, last_error=event.reason)
        return nxt, (EmitLine(f"ks: approval verification failed ({event.reason})."),)

    raise InvalidTransitionError(f"unhandled event {type(event).__name__} in state {st.value}")


# --- Notification & Effect Executor ---


def send_operator_notification(
    title: str,
    body: str,
    *,
    urgency: str = "normal",
    bell: bool = True,
    stderr: TextIO = sys.stderr,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run_cmd: Callable[..., Any] = subprocess.run,
) -> list[str]:
    """Best-effort terminal + desktop notification. Never raises or blocks."""
    env_map = os.environ if env is None else env
    channels: list[str] = []

    is_tty = bool(hasattr(stderr, "isatty") and stderr.isatty())
    if is_tty:
        if bell:
            try:
                stderr.write("\a")
                stderr.flush()
                channels.append("bell")
            except OSError:
                pass
        if env_map.get("TERM") not in (None, "", "dumb"):
            safe_msg = f"{title}: {body}".replace("\x07", " ").replace("\x1b", " ")
            try:
                # OSC 9 (Ghostty, iTerm2, WezTerm, ConEmu)
                stderr.write(f"\x1b]9;{safe_msg}\x07")
                stderr.flush()
                channels.append("osc9")
            except OSError:
                pass

    has_desktop = bool(env_map.get("DISPLAY") or env_map.get("WAYLAND_DISPLAY"))
    if has_desktop and env_map.get("KS_DISABLE_DESKTOP_NOTIFY") != "1":
        notify_bin = which("notify-send")
        if notify_bin:
            try:
                if run_cmd is subprocess.run:
                    subprocess.Popen(
                        [notify_bin, "-a", "keystone", "-u", urgency, title, body],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                else:
                    run_cmd(
                        [notify_bin, "-a", "keystone", "-u", urgency, title, body],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2.0,
                        check=False,
                    )
                channels.append("notify-send")
            except Exception:
                pass

    return channels


class HandoffController:
    """Stateful wrapper around the pure FSM that executes side effects and records timings."""

    def __init__(
        self,
        *,
        stderr: TextIO = sys.stderr,
        notify_fn: Callable[..., list[str]] | None = None,
        on_milestone: Callable[[str], None] | None = None,
        on_state_change: Callable[[HandoffSnapshot, HandoffEvent], None] | None = None,
    ) -> None:
        self.snapshot = HandoffSnapshot()
        self.stderr = stderr
        self._notify_fn = notify_fn or send_operator_notification
        self._on_milestone = on_milestone
        self._on_state_change = on_state_change
        self.notifications_sent: list[tuple[str, str, list[str]]] = []

    @property
    def state(self) -> HandoffState:
        return self.snapshot.state

    def dispatch(self, event: HandoffEvent) -> HandoffSnapshot:
        prev_state = self.snapshot.state
        nxt, effects = transition(self.snapshot, event)
        self.snapshot = nxt
        for eff in effects:
            if isinstance(eff, NotifyOperator):
                channels = self._notify_fn(
                    eff.title,
                    eff.body,
                    urgency=eff.urgency,
                    bell=eff.bell,
                    stderr=self.stderr,
                )
                self.notifications_sent.append((eff.title, eff.body, channels))
            elif isinstance(eff, EmitLine):
                print(eff.text, file=self.stderr, flush=True)
            elif isinstance(eff, RecordMilestone):
                if self._on_milestone is not None:
                    self._on_milestone(eff.name)
        if nxt.state != prev_state and self._on_state_change is not None:
            self._on_state_change(nxt, event)
        return nxt


# --- Transparent PTY Proxy for `ks-operator-fleet sign` ---

_PIN_PROMPT_RE = re.compile(
    rb"Enter\s+(?:PIN|passphrase)\s+for\s+",
    re.IGNORECASE,
)
_PRESENCE_PROMPT_RE = re.compile(
    rb"Confirm\s+user\s+presence\s+for\s+key|Touch\s+your\s+(?:authenticator|YubiKey|security\s+key)",
    re.IGNORECASE,
)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            raise
        view = view[n:]


def _pty_echo_enabled(fd: int) -> bool | None:
    try:
        attrs = termios.tcgetattr(fd)
        return bool(attrs[3] & termios.ECHO)
    except (OSError, termios.error):
        return None


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate and reap the entire signer process group cleanly."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def sign_plan_with_pty_handoff(
    cmd: Sequence[str],
    plan_json: str,
    controller: HandoffController,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 300.0,
    stdin_fd: int | None = None,
    stderr_fd: int | None = None,
    pin_submit_debounce_s: float = 0.15,
    touch_only_fallback_s: float = 0.60,
) -> dict[str, Any]:
    """Run `ks-operator-fleet sign` under a transparent PTY proxy.

    - `stdin` of the child receives `plan_json` over a pipe, while its
      controlling terminal (`/dev/tty`) is the PTY slave so `operator-fleet.mjs`
      and `ssh-keygen -Y sign` read the PIN directly from `/dev/tty` without
      `ks_cli` ever storing or logging PIN bytes.
    - `ECHO` is disabled on the PTY slave BEFORE spawning the child, and user
      input bytes (other than Ctrl-C) are only forwarded during `AWAITING_PIN`
      so early or late keystrokes can never be echoed into stderr or buffered.
    - `stdout` of the child stays a clean pipe carrying the JSON
      `{"message": ..., "signature": ...}` envelope.
    - As soon as OpenSSH prints `Confirm user presence` OR finishes reading the
      PIN (Enter pressed and child remains alive past `pin_submit_debounce_s`),
      the FSM transitions to `AWAITING_TOUCH` and renders explicit user text to
      touch the blinking YubiKey.
    """
    proc_env = dict(os.environ if env is None else env)
    if stdin_fd is None:
        try:
            stdin_fd = sys.stdin.fileno() if sys.stdin.isatty() else -1
        except (OSError, ValueError):
            stdin_fd = -1
    if stderr_fd is None:
        try:
            stderr_fd = controller.stderr.fileno()
        except (OSError, ValueError):
            stderr_fd = -1

    # Non-TTY fallback: require both stdin and stderr to be TTYs before taking
    # over terminal modes so `ks update 2>log` never hides prompts in a log file.
    if stdin_fd < 0 or stderr_fd < 0 or not os.isatty(stdin_fd) or not os.isatty(stderr_fd):
        res = subprocess.run(
            list(cmd),
            input=plan_json,
            stdout=subprocess.PIPE,
            text=True,
            env=proc_env,
            timeout=timeout_s,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError("signing failed or cancelled")
        try:
            return json.loads(res.stdout)
        except ValueError as exc:
            raise RuntimeError("invalid JSON from fleet operator signer") from exc

    master_fd, slave_fd = pty.openpty()
    saved_stdin_termios: list[Any] | None = None
    proc: subprocess.Popen[bytes] | None = None
    try:
        # Ensure ICRNL is enabled on the PTY slave so raw CR from stdin translates
        # cleanly to NL, while preserving default ECHO so we can observe OpenSSH's
        # `read_passphrase()` disabling ECHO while reading a PIN and restoring ECHO
        # once the PIN has been consumed. Stdin forwarding is strictly gated on
        # `not _pty_echo_enabled(master_fd)` so no input can ever be echoed.
        try:
            slave_attrs = termios.tcgetattr(slave_fd)
            slave_cfg = list(slave_attrs)
            slave_cfg[0] = int(slave_cfg[0]) | termios.ICRNL
            slave_cfg[3] = int(slave_cfg[3]) | termios.ECHO
            termios.tcsetattr(slave_fd, termios.TCSANOW, slave_cfg)
        except (OSError, termios.error) as exc:
            raise RuntimeError(f"failed to configure PTY slave: {exc}") from exc

        # Put the caller's real TTY into raw-input / no-echo mode while preserving
        # output post-processing (OPOST/ONLCR) so stderr lines never staircase.
        try:
            saved_stdin_termios = termios.tcgetattr(stdin_fd)
            raw_in = list(saved_stdin_termios)
            raw_in[0] = int(raw_in[0]) & ~(termios.ICRNL | termios.IXON)
            raw_in[3] = int(raw_in[3]) & ~(
                termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG
            )
            raw_in[6] = list(raw_in[6])
            raw_in[6][termios.VMIN] = 1
            raw_in[6][termios.VTIME] = 0
            termios.tcsetattr(stdin_fd, termios.TCSANOW, raw_in)
        except (OSError, termios.error) as exc:
            raise RuntimeError(f"failed to configure operator TTY: {exc}") from exc

        def _preexec() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        stdout_chunks: list[bytes] = []
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=slave_fd,
            env=proc_env,
            preexec_fn=_preexec,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(plan_json.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass

        stdout_fd = proc.stdout.fileno()
        os.set_blocking(stdout_fd, False)
        os.set_blocking(master_fd, False)

        deadline = time.monotonic() + timeout_s
        started_at = time.monotonic()
        tail_buf = bytearray()
        pin_enter_at: float | None = None
        stdout_eof = False
        master_eof = False

        def _write_user_tty(data: bytes) -> None:
            if stderr_fd >= 0:
                _write_all(stderr_fd, data)
            else:
                controller.stderr.write(data.decode("utf-8", errors="replace"))
                controller.stderr.flush()

        def _emit_touch_banner_if_ready() -> None:
            nonlocal pin_enter_at
            echo_now = _pty_echo_enabled(master_fd)
            # If the signer disabled ECHO again (e.g. delayed wrong-PIN retry or
            # second prompt without a matching regex), return to AWAITING_PIN so
            # subsequent operator input is never discarded.
            if echo_now is False:
                if controller.state == HandoffState.AWAITING_TOUCH:
                    controller.dispatch(PinPromptDetected())
                if pin_enter_at is not None and (time.monotonic() - pin_enter_at) >= pin_submit_debounce_s:
                    pin_enter_at = None
                return
            if controller.state == HandoffState.AWAITING_PIN and pin_enter_at is not None:
                elapsed = time.monotonic() - pin_enter_at
                # Require BOTH actual ECHO restoration (proving OpenSSH consumed
                # the PIN and exited read_passphrase) AND the debounce window
                # while the signer stays alive before showing the Touch banner.
                if (
                    echo_now is True
                    and elapsed >= pin_submit_debounce_s
                    and proc is not None
                    and proc.poll() is None
                ):
                    _write_user_tty(b"\r\n")
                    controller.dispatch(PinSubmitted())
                    pin_enter_at = None

        while not (stdout_eof and master_eof):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                raise RuntimeError("signing timed out waiting for YubiKey")

            watch_fds: list[int] = []
            if not master_eof:
                watch_fds.append(master_fd)
            if not stdout_eof:
                watch_fds.append(stdout_fd)
            if not master_eof and proc.poll() is None:
                watch_fds.append(stdin_fd)

            poll_timeout = min(remaining, 0.05)
            try:
                ready, _, _ = select.select(watch_fds, [], [], poll_timeout)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise

            if stdout_fd in ready:
                try:
                    chunk = os.read(stdout_fd, 65536)
                    if not chunk:
                        stdout_eof = True
                    else:
                        stdout_chunks.append(chunk)
                except BlockingIOError:
                    pass

            if master_fd in ready:
                try:
                    chunk = os.read(master_fd, 4096)
                    if not chunk:
                        master_eof = True
                    else:
                        _write_user_tty(chunk)
                        # Keep a bounded rolling window of PTY output (non-secret
                        # prompts only, since slave ECHO is disabled before spawn).
                        tail_buf.extend(chunk)
                        if len(tail_buf) > 1024:
                            del tail_buf[:-1024]

                        # Process prompt matches in stream order so combined chunks
                        # never drop a PIN or presence prompt.
                        while True:
                            m_pin = _PIN_PROMPT_RE.search(tail_buf)
                            m_pres = _PRESENCE_PROMPT_RE.search(tail_buf)
                            if m_pin and (not m_pres or m_pin.start() <= m_pres.start()):
                                pin_enter_at = None
                                if controller.state in (
                                    HandoffState.HANDOFF_READY,
                                    HandoffState.AWAITING_TOUCH,
                                ):
                                    controller.dispatch(PinPromptDetected())
                                del tail_buf[: m_pin.end()]
                            elif m_pres:
                                if controller.state in (
                                    HandoffState.HANDOFF_READY,
                                    HandoffState.AWAITING_PIN,
                                ):
                                    _write_user_tty(b"\r\n")
                                    controller.dispatch(PresencePromptDetected())
                                    pin_enter_at = None
                                del tail_buf[: m_pres.end()]
                            else:
                                break
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        master_eof = True
                    elif exc.errno != errno.EAGAIN:
                        raise

            if stdin_fd in ready:
                try:
                    user_bytes = os.read(stdin_fd, 256)
                except OSError:
                    user_bytes = b""
                if not user_bytes:
                    # Operator TTY reached EOF / hangup -> cancel cleanly.
                    _kill_process_group(proc)
                    raise KeyboardInterrupt()
                if b"\x03" in user_bytes:  # Ctrl-C
                    try:
                        os.killpg(proc.pid, signal.SIGINT)
                    except OSError:
                        _kill_process_group(proc)
                    raise KeyboardInterrupt()
                # Only forward credential bytes while the signer has disabled
                # PTY slave ECHO (proving it is actively reading a secret and
                # guaranteeing zero kernel echo of early/late keystrokes).
                if _pty_echo_enabled(master_fd) is False:
                    if controller.state in (HandoffState.HANDOFF_READY, HandoffState.AWAITING_TOUCH):
                        controller.dispatch(PinPromptDetected())
                    has_enter = b"\r" in user_bytes or b"\n" in user_bytes
                    try:
                        _write_all(master_fd, user_bytes)
                    except OSError:
                        pass
                    if has_enter:
                        pin_enter_at = time.monotonic()

            _emit_touch_banner_if_ready()

            # Touch-only FIDO2 keys (without verify-required) never emit a PIN
            # prompt; if the signer is still waiting after touch_only_fallback_s,
            # show the explicit touch instruction.
            if (
                controller.state == HandoffState.HANDOFF_READY
                and proc.poll() is None
                and (time.monotonic() - started_at) >= touch_only_fallback_s
            ):
                _write_user_tty(b"\r\n")
                controller.dispatch(PresencePromptDetected("touch-only key"))

            if proc.poll() is not None and stdout_eof and master_eof:
                break

        rc = proc.wait(timeout=5.0)
        if rc != 0:
            raise RuntimeError("signing failed or cancelled")
        raw_out = b"".join(stdout_chunks).decode("utf-8")
        try:
            return json.loads(raw_out)
        except ValueError as exc:
            raise RuntimeError("invalid JSON from fleet operator signer") from exc
    finally:
        if saved_stdin_termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved_stdin_termios)
            except (OSError, termios.error):
                pass
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            _kill_process_group(proc)
