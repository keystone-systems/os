"""Loopback HTTP and ephemeral signing fixtures shared by both cache consumers."""

from __future__ import annotations

import base64
import http.server
import socketserver
import subprocess
import threading
from functools import partial
from pathlib import Path


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return res


def _gen_ec_key(path: Path) -> None:
    _run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(path)])


def _sign_b64(key_path: Path, data_path: Path) -> str:
    res = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path), str(data_path)],
        capture_output=True,
        check=True,
    )
    return base64.b64encode(res.stdout).decode("ascii") + "\n"


def make_root(pki_dir: Path, subject: str, name: str = "root") -> tuple[Path, Path]:
    root_key = pki_dir / f"{name}.key"
    root_cert = pki_dir / f"{name}.pem"
    _gen_ec_key(root_key)
    root_cfg = pki_dir / f"{name}.cnf"
    root_cfg.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        f"CN = {subject}\n"
        "[v3_ca]\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    _run(
        [
            "openssl", "req", "-x509", "-new", "-key", str(root_key),
            "-sha256", "-days", "30", "-config", str(root_cfg),
            "-out", str(root_cert),
        ]
    )

    return root_key, root_cert


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class _ChannelServer:
    def __init__(self, root_dir: Path) -> None:
        handler = partial(_QuietHandler, directory=str(root_dir))
        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_ChannelServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
