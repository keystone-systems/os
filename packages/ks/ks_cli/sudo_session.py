"""Held upfront sudo sessions for ks update."""

from __future__ import annotations

import base64
import getpass
import os
import secrets
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT_BOOT = """
__ks_run() {
  local nonce=$1 has_input=$2 script a input="" rc
  shift 2
  script=$(printf %s "$1" | base64 -d)
  shift
  local -a args=()
  for a in "$@"; do args+=("$(printf %s "$a" | base64 -d)"); done
  if [[ $has_input == 1 ]]; then
    IFS= read -r input
    printf %s "$input" | base64 -d | bash -c "$script" ks-step "${args[@]}" | base64 -w0
    rc=${PIPESTATUS[2]}
    input=""
  else
    bash -c "$script" ks-step "${args[@]}" </dev/null | base64 -w0
    rc=${PIPESTATUS[0]}
  fi
  printf "\\n__ks_done %s %s\\n" "$nonce" "$rc"
}
printf "__ks_ready %s\\n" "$(id -u)"
while IFS= read -r __ks_line; do
  [[ $__ks_line == exit ]] && exit 0
  [[ $__ks_line == "__ks_run "* ]] || exit 2
  eval "$__ks_line"
done
"""

USER_BOOT = """
max=$1 tries=$2 root_boot=$3
if sudo -n true 2>/dev/null; then
  printf "__ks_auth nopasswd\\n"
  exec sudo -n -- timeout --kill-after=10 "$max" bash -c "$root_boot"
fi
attempt=0
while (( attempt < tries )); do
  printf "__ks_auth password\\n"
  IFS= read -r pw || exit 1
  if err=$(printf "%s\\n" "$pw" | LC_ALL=C sudo -S -k -p "" true 2>&1 >/dev/null); then
    pw=""
    printf "__ks_auth ok\\n"
    exec sudo -S -k -p "" -- timeout --kill-after=10 "$max" bash -c "$root_boot"
  fi
  pw=""
  case $err in
    *"Sorry, try again"* | *"incorrect password"*) ;;
    *) printf "%s\\n" "$err" >&2; break ;;
  esac
  attempt=$((attempt + 1))
  if (( attempt < tries )); then
    printf "__ks_auth retry\\n"
  fi
done
printf "__ks_auth fail\\n"
exit 1
"""


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _tty_is_char(path: str) -> bool:
    try:
        st = os.stat(path)
        if not stat.S_ISCHR(st.st_mode):
            return False
        fd = os.open(path, os.O_RDONLY)
        try:
            termios.tcgetattr(fd)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


def _tty_flush(path: str) -> None:
    if not _tty_is_char(path):
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        finally:
            os.close(fd)
    except OSError:
        pass


def _readline_timeout(fd: int, timeout_s: float = 120.0) -> str | None:
    """Read a single LF-terminated line from fd with a timeout."""
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            return None
        ch = os.read(fd, 1)
        if not ch:
            return buf.decode("utf-8", errors="replace") if buf else None
        if ch == b"\n":
            return buf.decode("utf-8", errors="replace")
        buf.extend(ch)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


@dataclass
class _OwnedChannel:
    host: str
    target: str
    channel_dir: Path
    proc: subprocess.Popen[bytes]
    ready: bool = False


class SudoSessionManager:
    """Manages upfront held remote root shells and local sudo keepalive."""

    def __init__(self) -> None:
        self._owned: dict[str, _OwnedChannel] = {}
        self._created_dir: Path | None = None
        self._saved_termios: tuple[str, list[object]] | None = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None

    def _sudo_dir(self) -> Path:
        if self._created_dir is not None:
            return self._created_dir
        xdg = os.environ.get("XDG_RUNTIME_DIR", "")
        base = (
            xdg
            if (xdg and os.path.isdir(xdg) and os.access(xdg, os.W_OK))
            else (os.environ.get("TMPDIR") or "/tmp")
        )
        created = Path(tempfile.mkdtemp(prefix="ks-sudo.", dir=base))
        os.chmod(created, 0o700)
        self._created_dir = created
        return created

    def prompt_begin(self) -> None:
        if self._saved_termios is not None:
            return
        tty = os.environ.get("KS_SUDO_TTY") or "/dev/tty"
        if not _tty_is_char(tty):
            return
        try:
            fd = os.open(tty, os.O_RDONLY)
            try:
                attrs = termios.tcgetattr(fd)
                muted = list(attrs)
                muted[3] = int(muted[3]) & ~termios.ECHO
                termios.tcsetattr(fd, termios.TCSANOW, muted)
                self._saved_termios = (tty, attrs)
            finally:
                os.close(fd)
        except OSError:
            pass

    def prompt_end(self) -> None:
        if self._saved_termios is None:
            return
        tty, attrs = self._saved_termios
        self._saved_termios = None
        _tty_flush(tty)
        try:
            fd = os.open(tty, os.O_RDONLY)
            try:
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            finally:
                os.close(fd)
        except OSError:
            pass

    def has(self, host: str) -> bool:
        channel = self._owned.get(host)
        return channel is not None and channel.ready and channel.proc.poll() is None

    def open(
        self,
        host: str,
        target: str,
        ssh_opts: Sequence[str],
        *,
        master: str | None = None,
    ) -> int:
        """Open a held root shell on host. Returns 0=ok, 1=auth failed, 2=unavailable."""
        if self.has(host):
            return 0
        self._close_one(host)
        sudo_dir = self._sudo_dir()
        d = sudo_dir / host
        tty = os.environ.get("KS_SUDO_TTY") or "/dev/tty"
        max_sec = os.environ.get("KS_SUDO_MAX_SECONDS") or "21600"
        tries = "3"
        master_path = master or os.environ.get("KS_SUDO_MASTER") or str(d / "ssh")
        ssh_base = [
            "-o",
            f"ControlPath={master_path}",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=6",
            *ssh_opts,
        ]
        own_mute = False
        if self._saved_termios is None:
            self.prompt_begin()
            own_mute = self._saved_termios is not None

        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(mode=0o700, parents=True)

        # Authenticate SSH in the foreground, once.
        master_alive = False
        if os.path.exists(master_path) and stat.S_ISSOCK(os.stat(master_path).st_mode):
            chk = subprocess.run(
                ["ssh", "-S", master_path, "-O", "check", target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            master_alive = chk.returncode == 0
        if not master_alive:
            conn = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "ControlMaster=yes",
                    "-o",
                    "ControlPersist=10m",
                    *ssh_base,
                    "-fN",
                    target,
                ],
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if conn.returncode != 0:
                shutil.rmtree(d, ignore_errors=True)
                if own_mute:
                    self.prompt_end()
                print(f"sudo-session: could not connect to {host} ({target})", file=sys.stderr)
                return 2

        remote_cmd = " ".join(
            shlex.quote(arg)
            for arg in ("bash", "-c", USER_BOOT, "ks-sudo", max_sec, tries, ROOT_BOOT)
        )
        try:
            proc = subprocess.Popen(
                [
                    "ssh",
                    "-o",
                    "ControlMaster=no",
                    "-o",
                    "BatchMode=yes",
                    *ssh_base,
                    "-T",
                    target,
                    remote_cmd,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                close_fds=True,
            )
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            if own_mute:
                self.prompt_end()
            raise
        assert proc.stdin is not None and proc.stdout is not None
        w_fd, r_fd = proc.stdin.fileno(), proc.stdout.fileno()
        self._owned[host] = _OwnedChannel(host, target, d, proc)

        line = _readline_timeout(r_fd, 120.0)
        if line is None:
            self._close_one(host)
            if own_mute:
                self.prompt_end()
            print(f"sudo-session: no sudo session on {host}", file=sys.stderr)
            return 2

        if line == "__ks_auth nopasswd":
            pass
        elif line == "__ks_auth password":
            try:
                tty_in = open(tty, "r", encoding="utf-8", errors="replace")
            except OSError:
                self._close_one(host)
                if own_mute:
                    self.prompt_end()
                print(
                    f"sudo-session: {host} needs a sudo password and no terminal is available",
                    file=sys.stderr,
                )
                return 2

            is_char = _tty_is_char(tty)
            tty_out = open(tty, "a", encoding="utf-8") if is_char else sys.stderr
            auth_ok = False
            why = "failed"
            user = os.environ.get("USER") or getpass.getuser()
            try:
                while True:
                    _tty_flush(tty)
                    tty_out.write(f"[sudo] password for {user} on {host}: ")
                    tty_out.flush()
                    pw_line = tty_in.readline()
                    tty_out.write("\n")
                    tty_out.flush()
                    if not pw_line:
                        why = "cancelled"
                        break
                    pw = pw_line.rstrip("\r\n")
                    try:
                        _write_all(w_fd, (pw + "\n").encode("utf-8"))
                    except OSError:
                        pw = ""
                        why = "interrupted (the session ended)"
                        break
                    reply = _readline_timeout(r_fd, 120.0)
                    if reply is None:
                        pw = ""
                        why = "interrupted (the session ended or timed out)"
                        break
                    if reply == "__ks_auth ok":
                        try:
                            _write_all(w_fd, (pw + "\n").encode("utf-8"))
                        except OSError:
                            pw = ""
                            why = "interrupted (the session ended)"
                            break
                        pw = ""
                        auth_ok = True
                        break
                    if reply == "__ks_auth retry":
                        pw = ""
                        next_line = _readline_timeout(r_fd, 120.0)
                        if next_line != "__ks_auth password":
                            break
                        tty_out.write("Sorry, try again.\n")
                        tty_out.flush()
                    else:
                        pw = ""
                        break
            finally:
                tty_in.close()
                if is_char:
                    tty_out.close()

            if not auth_ok:
                self._close_one(host)
                if own_mute:
                    self.prompt_end()
                print(f"sudo-session: sudo authentication {why} on {host}", file=sys.stderr)
                return 1
        else:
            self._close_one(host)
            if own_mute:
                self.prompt_end()
            print(f"sudo-session: unexpected sudo session reply from {host}", file=sys.stderr)
            return 2

        ready_line = _readline_timeout(r_fd, 120.0)
        if ready_line != "__ks_ready 0":
            self._close_one(host)
            if own_mute:
                self.prompt_end()
            print(f"sudo-session: sudo authentication failed on {host}", file=sys.stderr)
            return 1

        self._owned[host].ready = True
        if own_mute:
            self.prompt_end()
        print(f"sudo: holding a root session on {host}", file=sys.stderr)
        return 0

    def run(
        self,
        host: str,
        script: str,
        *args: str,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str]:
        """Run script as root on host over the held SSH session."""
        if not self.has(host):
            print(f"sudo-session: no root session on {host}", file=sys.stderr)
            return 125, ""
        proc = self._owned[host].proc
        assert proc.stdin is not None and proc.stdout is not None
        w_fd, r_fd = proc.stdin.fileno(), proc.stdout.fileno()
        has_input = 1 if input_bytes is not None else 0
        nonce = secrets.token_hex(8)
        parts = [f"__ks_run {nonce} {has_input} '{_b64(script)}'"]
        for a in args:
            parts.append(f"'{_b64(a)}'")
        msg = " ".join(parts) + "\n"

        try:
            _write_all(w_fd, msg.encode("utf-8"))
            if input_bytes is not None:
                _write_all(w_fd, base64.b64encode(input_bytes) + b"\n")
        except OSError:
            print(f"sudo-session: root session on {host} ended", file=sys.stderr)
            return 125, ""
        data_line = _readline_timeout(r_fd, 86400.0)
        marker_line = _readline_timeout(r_fd, 86400.0) if data_line is not None else None

        if data_line is None or marker_line is None:
            print(f"sudo-session: root session on {host} ended", file=sys.stderr)
            return 125, ""
        prefix = f"__ks_done {nonce} "
        if not marker_line.startswith(prefix):
            print(f"sudo-session: root session on {host} is out of step", file=sys.stderr)
            return 125, ""
        try:
            rc = int(marker_line[len(prefix) :].strip())
        except ValueError:
            return 125, ""
        stdout = base64.b64decode(data_line).decode("utf-8", errors="replace") if data_line else ""
        return rc, stdout

    def hold_local(self) -> int:
        """Validate local sudo ticket and keep it fresh on a daemon thread."""
        if self._keepalive_thread is not None:
            return 0
        probe = subprocess.run(
            ["sudo", "-n", "-v"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode != 0:
            try:
                tty_fd = open("/dev/tty", "r", encoding="utf-8")
            except OSError:
                return 2
            try:
                res = subprocess.run(["sudo", "-v"], stdin=tty_fd, check=False)
                if res.returncode != 0:
                    return 1
            finally:
                tty_fd.close()

        interval = float(os.environ.get("KS_SUDO_KEEPALIVE_SECONDS") or "60")

        def _loop() -> None:
            while not self._keepalive_stop.wait(interval):
                r = subprocess.run(
                    ["sudo", "-n", "-v"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if r.returncode != 0:
                    return

        t = threading.Thread(target=_loop, daemon=True)
        t.start()
        self._keepalive_thread = t
        return 0

    def require_local(self, host: str) -> None:
        """Check the held ticket without triggering another password prompt."""
        probe = subprocess.run(
            ["sudo", "-n", "-v"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode != 0:
            raise RuntimeError(f"ks: lost the held sudo session on {host}")

    def _close_one(self, host: str) -> None:
        ch = self._owned.pop(host, None)
        if ch is None:
            return
        if ch.proc.stdin is not None:
            if ch.ready:
                try:
                    _write_all(ch.proc.stdin.fileno(), b"exit\n")
                except OSError:
                    pass
            ch.proc.stdin.close()
        if ch.proc.stdout is not None:
            ch.proc.stdout.close()
        try:
            ch.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                ch.proc.terminate()
                ch.proc.wait(timeout=1.0)
            except Exception:
                try:
                    os.kill(ch.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        subprocess.run(
            ["ssh", "-o", f"ControlPath={ch.channel_dir / 'ssh'}", "-O", "exit", ch.target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        shutil.rmtree(ch.channel_dir, ignore_errors=True)

    def close_owned(self) -> None:
        for host in list(self._owned.keys()):
            self._close_one(host)
        self._keepalive_stop.set()
        self._keepalive_thread = None
        if self._created_dir is not None:
            shutil.rmtree(self._created_dir, ignore_errors=True)
            self._created_dir = None
        self.prompt_end()
