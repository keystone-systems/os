"""Remote SSH / mobile terminal detection and OpenBao token-paste fallback.

Shared across `ks update`, `ks publish`, `ks secrets ssh-cert`, and
`sign-intermediate` so interactive remote SSH sessions (including iOS Termius
and reattached tmux sessions with an active SSH client) never block on a local
USB YubiKey or an unreachable `http://localhost:8250/oidc/callback` listener.
"""

from __future__ import annotations

import getpass
import os
import platform
import subprocess
import sys
from collections.abc import Callable, Mapping

from pathlib import Path

_REMOTE_SSH_ENV_VARS = ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")
_REMOTE_TERMINAL_HINTS = ("termius",)
_FOCUS_SEQUENCES = ("\x1b[I", "\x1b[O")


def _env_has_remote_ssh_markers(env: Mapping[str, str]) -> bool:
    if any(env.get(var) for var in _REMOTE_SSH_ENV_VARS):
        return True
    for key in ("TERM_PROGRAM", "LC_TERMINAL"):
        val = (env.get(key) or "").strip().lower()
        if any(hint in val for hint in _REMOTE_TERMINAL_HINTS):
            return True
    return False


def _read_proc_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        k, v = entry.split(b"=", 1)
        result[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return result


def _tmux_has_remote_ssh_client(env: Mapping[str, str]) -> bool:
    """Return True when any live tmux client attached to this session runs over SSH."""
    if not env.get("TMUX"):
        return False
    cmd = ["tmux", "list-clients", "-F", "#{client_pid}"]
    pane = (env.get("TMUX_PANE") or "").strip()
    if pane:
        try:
            sess = subprocess.run(
                ["tmux", "display-message", "-p", "-t", pane, "#{session_id}"],
                env=dict(env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1,
                check=False,
            )
            session_id = sess.stdout.strip() if sess.returncode == 0 else ""
            if session_id:
                cmd = ["tmux", "list-clients", "-t", session_id, "-F", "#{client_pid}"]
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc = subprocess.run(
            cmd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        pid_str = line.strip()
        if not pid_str.isdigit():
            continue
        if _env_has_remote_ssh_markers(_read_proc_environ(int(pid_str))):
            return True
    return False


def is_remote_ssh_session(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running inside a remote SSH or mobile terminal session."""
    e = os.environ if env is None else env
    if _env_has_remote_ssh_markers(e):
        return True
    return _tmux_has_remote_ssh_client(e)


def is_headless_linux_terminal(
    env: Mapping[str, str] | None = None,
    *,
    system_name: str | None = None,
) -> bool:
    """Return True on Linux terminals without a graphical display session."""
    e = os.environ if env is None else env
    sys_name = platform.system() if system_name is None else system_name
    return sys_name == "Linux" and not (e.get("DISPLAY") or e.get("WAYLAND_DISPLAY"))


def is_remote_or_headless_tty(
    env: Mapping[str, str] | None = None,
    *,
    stdin_isatty: bool | None = None,
    system_name: str | None = None,
) -> bool:
    """Return True for interactive remote SSH or headless Linux TTY sessions."""
    if stdin_isatty is None:
        try:
            tty = sys.stdin.isatty()
        except Exception:
            tty = False
    else:
        tty = stdin_isatty
    if not tty:
        return False
    return is_remote_ssh_session(env) or is_headless_linux_terminal(
        env, system_name=system_name
    )


def _strip_focus_events(value: str, edge: str) -> str:
    while True:
        prev = value
        value = value.strip(edge)
        for seq in _FOCUS_SEQUENCES:
            value = value.removeprefix(seq).removesuffix(seq)
        if value == prev:
            return value


def checked_openbao_token(value: str, label: str = "OpenBao token") -> str:
    """Sanitize mobile/SSH focus-reporting and bracketed-paste wrappers from a token."""
    edge = " \r\n"
    value = _strip_focus_events(value, edge)
    value = value.removeprefix("\x1b[200~").removesuffix("\x1b[201~")
    value = _strip_focus_events(value, edge)
    if not value:
        raise ValueError(f"empty {label}")
    if not all("!" <= char <= "~" for char in value):
        raise ValueError(
            f"{label} contains control characters, spaces or non-ASCII text. "
            "Paste only the token as plain text on one line."
        )
    return value


def prompt_openbao_token(
    base_url: str,
    *,
    role: str = "admin",
    prompt_fn: Callable[[str], str] | None = None,
) -> str:
    """Guide remote SSH / mobile users to copy a token from OpenBao Web UI."""
    ui_url = f"{base_url.rstrip('/')}/ui/"
    role_note = "" if role == "admin" else " (do NOT leave Role blank — blank defaults to 'admin')"
    print(
        "\nRemote SSH/headless session detected (localhost OIDC callback is unreachable from a phone/remote client).\n"
        f"  1. Open {ui_url}\n"
        f"  2. Sign in with OIDC -> Role: {role}{role_note}\n"
        "  3. Tap the profile icon (top-right) -> Copy token\n"
        "  The CLI attempts to revoke accepted input on exit. Sign out if the paste fails.\n",
        file=sys.stderr,
        flush=True,
    )
    reader = prompt_fn if prompt_fn is not None else getpass.getpass
    if prompt_fn is None and sys.stderr.isatty():
        # Disable terminal focus reporting and bracketed paste during hidden input.
        sys.stderr.write("\x1b[?1004l\x1b[?2004l")
        sys.stderr.flush()
    while True:
        try:
            tok = reader(f"Paste OpenBao {role} token (hidden, Enter to cancel): ") or ""
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("ks: aborted OpenBao token prompt") from None
        if not tok.strip(" \t\r\n"):
            raise SystemExit("ks: empty OpenBao token")
        try:
            return checked_openbao_token(tok, "OpenBao token")
        except ValueError as exc:
            if prompt_fn is not None:
                raise SystemExit(f"ks: {exc}") from None
            print(
                f"ks: {exc} Try pasting again (or press Enter to cancel).",
                file=sys.stderr,
                flush=True,
            )
