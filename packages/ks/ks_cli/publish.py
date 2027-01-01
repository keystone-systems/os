"""Zero-SOPS fleet Nix cache & signed channel publisher (`ks publish`).

Host-agnostic stdlib-only Python command shared by local workstations and CI
(Forgejo Actions via `--ci`). Reads fleet publishing config from
`fleet-trust.json`, authenticates to OpenBao via Kanidm OIDC (local) or Forgejo
JWT OIDC (`--ci`), reads S3 + Nix cache signing credentials from OpenBao KV
(never SOPS), builds OS/Home closures, uploads missing NARs to the S3 binary
cache, signs canonical `manifest.json` payloads with ephemeral OpenBao
`pki_fleet_int` (or break-glass YubiKey PIV slot 9C) leaf certs, and verifies
every published manifest offline via `ks_cli.signed_cache._verify_x509_chain`.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import http.server
import json
import os
import re
import secrets as py_secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from ks_cli import signed_cache
from ks_cli.remote_terminal import (
    checked_openbao_token,
    is_remote_or_headless_tty,
    prompt_openbao_token,
)

OIDC_CALLBACK_PORT = 8250
REV_RE = re.compile(r"^[0-9a-f]{40}$")
SYSTEM_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+$")
ATTR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*$")
_AUTH_NIX_ERROR_RE = re.compile(
    r"fatal: (could not read (Username|Password)|Authentication failed|.*requested URL returned error: (401|403))|HTTP error (401|403)|Permission denied \(publickey",
    re.IGNORECASE,
)
_TRANSIENT_NIX_ERROR_RE = re.compile(
    r"returned error: 50[0234]|HTTP error 50[0234]|Timeout was reached|Connection timed out|Could not resolve host|Failed to connect to",
    re.IGNORECASE,
)
_SANDBOX_BUILD_FAIL_RE = re.compile(
    r"builder for '[^']+\.drv' failed|Cannot build '[^']+\.drv'",
    re.IGNORECASE,
)
_BUILD_RETRY_DELAYS: tuple[int, ...] = (5, 20)


def note(msg: str) -> None:
    print(f"ks publish: {msg}", file=sys.stderr, flush=True)


@contextmanager
def _progress(label: str, *, ci: bool) -> Iterator[None]:
    if ci or os.environ.get("CI") or os.environ.get("TERM") == "dumb" or not sys.stderr.isatty():
        note(label)
        yield
        return

    stream = sys.stderr
    started = time.monotonic()
    finished = threading.Event()

    def render(end: str = "") -> None:
        elapsed = int(time.monotonic() - started)
        timer = f" [{elapsed // 60}m {elapsed % 60:02d}s]"
        description = f"ks publish: {label}"
        width = shutil.get_terminal_size().columns - 1
        if len(description) + len(timer) > width:
            description = description[:max(0, width - len(timer) - 1)] + "…"
        status = (description + timer)[:width]
        print(f"\r\033[2K{status}", file=stream, end=end, flush=True)

    def refresh() -> None:
        while not finished.wait(1):
            render()

    render()
    ticker = threading.Thread(target=refresh)
    ticker.start()
    completed = False
    try:
        yield
        completed = True
    finally:
        finished.set()
        ticker.join()
        if completed:
            print("\r\033[2K", file=stream, end="", flush=True)
        else:
            render("\n")


def die(msg: str, code: int = 1) -> None:
    print(f"ks publish: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


@dataclass(frozen=True)
class PublishConfig:
    cache_url: str
    trusted_public_keys: tuple[str, ...]
    hosts: tuple[str, ...]
    openbao_url: str
    root_ca_file: Path
    kv_path: str
    os_channel_subject: str
    home_channel_subject: str
    os_pki_role: str
    home_pki_role: str
    os_jwt_role: str
    home_targets: tuple[str, ...]
    system: str


def load_publish_config(flake: Path) -> PublishConfig:
    trust_path = flake / "fleet-trust.json"
    if not trust_path.is_file():
        die(f"missing {trust_path}; initialize fleet-trust.json first")
    try:
        data = json.loads(trust_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"failed to parse {trust_path}: {exc}")

    cache_url = str(data.get("cache") or "").rstrip("/")
    if not cache_url.startswith("https://"):
        die(f"fleet-trust.json 'cache' must be an https:// URL (got {cache_url!r})")

    pub_keys = tuple(str(k).strip() for k in (data.get("trustedPublicKeys") or []) if str(k).strip())
    if not pub_keys:
        die("fleet-trust.json must declare at least one entry in 'trustedPublicKeys'")

    modes = data.get("modes") or {}
    hosts = tuple(sorted(str(h) for h in modes.keys()))
    if not hosts:
        die("fleet-trust.json 'modes' must declare at least one fleet host")

    pub = data.get("publish") or {}
    openbao_url = str(
        os.environ.get("OPENBAO_URL")
        or os.environ.get("VAULT_ADDR")
        or pub.get("openbaoUrl")
        or ""
    ).rstrip("/")
    root_ca_rel = str(pub.get("rootCaFile") or "fleet-root-ca.pem")
    root_ca_file = (flake / root_ca_rel).resolve()
    kv_path = str(pub.get("kvPath") or "platform/keystone-cache").strip("/")
    os_subject = str(pub.get("osChannelSubject") or "").strip()
    home_subject = str(pub.get("homeChannelSubject") or "").strip()
    if not os_subject:
        die("fleet-trust.json 'publish.osChannelSubject' is required (e.g. 'os-channel.example.com')")
    if not home_subject:
        home_subject = os_subject.replace("os-channel.", "home-channel.", 1)

    home_targets = tuple(str(t).strip() for t in (pub.get("homeTargets") or []) if str(t).strip())
    return PublishConfig(
        cache_url=cache_url,
        trusted_public_keys=pub_keys,
        hosts=hosts,
        openbao_url=openbao_url,
        root_ca_file=root_ca_file,
        kv_path=kv_path,
        os_channel_subject=os_subject,
        home_channel_subject=home_subject,
        os_pki_role=str(pub.get("osPkiRole") or "os-channel-signing"),
        home_pki_role=str(pub.get("homePkiRole") or "home-channel-signing"),
        os_jwt_role=str(pub.get("osJwtRole") or "ks-config-os-channel"),
        home_targets=home_targets,
        system=str(pub.get("system") or "x86_64-linux"),
    )


def _ssl_ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def _openbao_request(
    base_url: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    method: str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
        die(f"OpenBao URL must use https:// (got {base_url!r})")
    url = f"{base_url.rstrip('/')}/v1/{path.lstrip('/')}"
    headers = {"Accept": "application/json"}
    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    if token:
        headers["X-Vault-Token"] = token
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        die(f"OpenBao API {path} failed (HTTP {exc.code})")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        die(f"OpenBao API {path} error: {exc}")
    raise AssertionError("unreachable")


def _revoke_openbao_token(base_url: str, token: str) -> None:
    if not token or not base_url:
        return
    try:
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/v1/auth/token/revoke-self",
            data=b"",
            headers={"X-Vault-Token": token},
            method="POST",
        )
        with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=10):
            pass
    except Exception:
        pass


def _oidc_browser_login(base_url: str, *, role: str = "admin") -> str:
    redirect_uri = f"http://localhost:{OIDC_CALLBACK_PORT}/oidc/callback"
    client_nonce = py_secrets.token_urlsafe(32)
    init = _openbao_request(
        base_url,
        "auth/oidc/oidc/auth_url",
        payload={"role": role, "redirect_uri": redirect_uri, "client_nonce": client_nonce},
    )
    auth_url = (init.get("data") or {}).get("auth_url")
    if not auth_url:
        die("OpenBao OIDC auth_url response missing data.auth_url")

    callback_params: dict[str, str] = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oidc/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            for key in ("state", "code", "error", "error_description"):
                if qs.get(key):
                    callback_params[key] = qs[key][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body><h3>OpenBao login complete. You may close this tab.</h3></body></html>")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", OIDC_CALLBACK_PORT), _Handler)
    server.timeout = 180
    note(f"open this URL to authenticate to OpenBao (role={role}):\n  {auth_url}")
    try:
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", auth_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(auth_url)
    except Exception:
        pass
    try:
        server.handle_request()
    finally:
        server.server_close()

    if callback_params.get("error"):
        die(f"OpenBao OIDC error: {callback_params.get('error_description') or callback_params['error']}")
    if not callback_params.get("code") or not callback_params.get("state"):
        die("OpenBao OIDC login timed out or returned no authorization code")

    query = urllib.parse.urlencode(
        {
            "state": callback_params["state"],
            "code": callback_params["code"],
            "client_nonce": client_nonce,
        }
    )
    resp = _openbao_request(base_url, f"auth/oidc/oidc/callback?{query}")
    token = (resp.get("auth") or {}).get("client_token")
    if not token:
        die("OpenBao OIDC callback returned no client_token")
    return str(token)


def acquire_openbao_token(
    base_url: str,
    *,
    ci_mode: bool,
    jwt_role: str,
    oidc_role: str = "admin",
    env: Mapping[str, str] | None = None,
    stdin_isatty: bool | None = None,
    system_name: str | None = None,
    prompt_fn: Callable[[str], str] | None = None,
) -> tuple[str, bool]:
    """Return `(token, should_revoke_on_exit)`."""
    e = os.environ if env is None else env
    for key in ("OPENBAO_TOKEN", "BAO_TOKEN", "VAULT_TOKEN"):
        raw = (e.get(key) or "").strip()
        if raw:
            try:
                return checked_openbao_token(raw, key), False
            except ValueError as exc:
                die(str(exc))

    req_url = e.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    req_tok = e.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if ci_mode or (req_url and req_tok):
        if not req_url or not req_tok:
            die("--ci requires ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        parsed = urllib.parse.urlparse(req_url)
        if parsed.scheme != "https":
            die(f"unexpected OIDC token URL scheme: {parsed.scheme!r}")
        qs = urllib.parse.parse_qs(parsed.query)
        qs["audience"] = [f"openbao-{jwt_role}"]
        full_url = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(qs, doseq=True)))
        req = urllib.request.Request(full_url, headers={"Authorization": f"bearer {req_tok}"})
        try:
            with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=20) as resp:
                oidc_jwt = str(json.loads(resp.read().decode("utf-8")).get("value") or "")
        except Exception as exc:
            die(f"failed to fetch Forgejo OIDC token: {exc}")
        if not oidc_jwt:
            die("Forgejo OIDC token endpoint returned empty value")
        login = _openbao_request(base_url, "auth/jwt-forgejo/login", payload={"role": jwt_role, "jwt": oidc_jwt})
        token = str((login.get("auth") or {}).get("client_token") or "")
        if not token:
            die("OpenBao jwt-forgejo login returned no client_token")
        return token, True

    if is_remote_or_headless_tty(env=e, stdin_isatty=stdin_isatty, system_name=system_name):
        return prompt_openbao_token(base_url, role=oidc_role, prompt_fn=prompt_fn), True

    return _oidc_browser_login(base_url, role=oidc_role), True


@contextmanager
def _openbao_session(cfg: PublishConfig, *, ci: bool) -> Iterator[str]:
    if ci:
        note("authenticating to OpenBao")
    token, revoke = acquire_openbao_token(cfg.openbao_url, ci_mode=ci, jwt_role=cfg.os_jwt_role)
    try:
        yield token
    finally:
        if revoke:
            _revoke_openbao_token(cfg.openbao_url, token)


def load_cache_creds_from_openbao(
    base_url: str,
    token: str,
    kv_path: str,
    *,
    need_nix_signing_key: bool,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Fetch AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, NIX_CACHE_SIGNING_KEY from OpenBao KV v2."""
    e = os.environ if env is None else env
    out = {
        "AWS_ACCESS_KEY_ID": e.get("AWS_ACCESS_KEY_ID", ""),
        "AWS_SECRET_ACCESS_KEY": e.get("AWS_SECRET_ACCESS_KEY", ""),
        "NIX_CACHE_SIGNING_KEY": e.get("NIX_CACHE_SIGNING_KEY", ""),
    }
    missing_aws = not out["AWS_ACCESS_KEY_ID"] or not out["AWS_SECRET_ACCESS_KEY"]
    missing_nix = need_nix_signing_key and not out["NIX_CACHE_SIGNING_KEY"]
    if not missing_aws and not missing_nix:
        return out

    resp = _openbao_request(base_url, f"secret/data/{kv_path.lstrip('/')}", token=token)
    kv = (resp.get("data") or {}).get("data") or {}
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "NIX_CACHE_SIGNING_KEY"):
        if not out[key] and kv.get(key):
            out[key] = str(kv[key])
    if not out["AWS_ACCESS_KEY_ID"] or not out["AWS_SECRET_ACCESS_KEY"]:
        die(f"missing AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY in env and OpenBao secret/data/{kv_path}")
    if need_nix_signing_key and not out["NIX_CACHE_SIGNING_KEY"]:
        die(f"missing NIX_CACHE_SIGNING_KEY in env and OpenBao secret/data/{kv_path}")
    return out


def issue_openbao_leaf(
    base_url: str,
    token: str,
    *,
    pki_role: str,
    common_name: str,
    root_ca_file: Path,
    work_dir: Path,
    prefix: str,
    ttl: str = "720h",
) -> tuple[Path, Path, Path]:
    resp = _openbao_request(
        base_url,
        f"pki_fleet_int/issue/{pki_role}",
        token=token,
        payload={"common_name": common_name, "ttl": ttl},
    )
    data = resp.get("data") or {}
    key_pem = str(data.get("private_key") or "")
    cert_pem = str(data.get("certificate") or "")
    ca_chain = data.get("ca_chain") or []
    chain_pem = "\n".join(str(c) for c in ca_chain) + "\n"
    if not key_pem or not cert_pem or not ca_chain:
        die(f"OpenBao pki_fleet_int/issue/{pki_role} returned incomplete cert material")

    key_path = work_dir / f"{prefix}.key"
    crt_path = work_dir / f"{prefix}.crt"
    chain_path = work_dir / f"{prefix}.chain"
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, key_pem.encode("utf-8"))
    finally:
        os.close(fd)
    crt_path.write_text(cert_pem, encoding="utf-8")
    chain_path.write_text(chain_pem, encoding="utf-8")
    return key_path, crt_path, chain_path


_PUBLICATION_FILES = {
    "manifest": ("manifest.json", "application/json"),
    "signature": ("manifest.json.sig", "text/plain"),
    "certificate": ("manifest.json.cert", "application/x-pem-file"),
    "chain": ("manifest.json.chain", "application/x-pem-file"),
}


def _publication_failure(
    operation: str, result: subprocess.CompletedProcess, env: Mapping[str, str],
) -> None:
    stderr = (result.stderr or b"").decode("utf-8", errors="replace")
    sensitive = {
        env.get(key, "") for key in (
            "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
            "NIX_CACHE_SIGNING_KEY", "BAO_TOKEN", "VAULT_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        )
    }
    for value in sorted(sensitive - {""}, key=len, reverse=True):
        stderr = stderr.replace(value, "[redacted]")
    stderr = "".join(char if char.isprintable() else " " for char in stderr).strip()
    detail = f": {stderr[:2000]}" if stderr else ""
    die(f"{operation} failed (exit {result.returncode}){detail}")


def _s3_publication_io(cache_url: str, rel_dir: str, creds: Mapping[str, str], tmp: Path):
    url = urllib.parse.urlsplit(cache_url)
    endpoint = f"{url.scheme}://{url.netloc}"
    bucket, _, prefix = url.path.strip("/").partition("/")
    key_dir = f"{prefix}/{rel_dir}" if prefix else rel_dir
    diagnostic_env = {**os.environ, **creds}
    env = {**diagnostic_env, "AWS_EC2_METADATA_DISABLED": "true"}
    env.pop("NIX_CACHE_SIGNING_KEY", None)
    body = tmp / "s3-body"

    def command(operation: str, name: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["aws", "--endpoint-url", endpoint, "s3api", operation,
             "--bucket", bucket, "--key", f"{key_dir}/{name}", *args],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False,
        )

    def get(name: str) -> bytes | None:
        result = command("get-object", name, str(body))
        if result.returncode:
            if re.search(rb"\((?:NoSuchKey|404)\) when calling the GetObject operation", result.stderr):
                return None
            _publication_failure(f"S3 get-object {name}", result, diagnostic_env)
        return body.read_bytes()

    def put(name: str, data: bytes, content_type: str, *, immutable: bool) -> bool:
        body.write_bytes(data)
        condition = ["--if-none-match", "*"] if immutable else []
        result = command(
            "put-object", name, "--body", str(body), "--cache-control", "no-cache",
            "--content-type", content_type, *condition,
        )
        if immutable and result.returncode and re.search(
            rb"\((?:PreconditionFailed|ConditionalRequestConflict|412|409)\) when calling the PutObject operation",
            result.stderr,
        ):
            return False
        if result.returncode:
            _publication_failure(f"S3 put-object {name}", result, diagnostic_env)
        return True

    return get, put


def _read_back_publication(base_url: str, rel_dir: str) -> dict[str, str]:
    result = {}
    for field, (name, _) in _PUBLICATION_FILES.items():
        url = f"{base_url.rstrip('/')}/{rel_dir}/{name}"
        response = subprocess.run(
            ["curl", "-qfsS", "--proto", "=https", "--max-time", "20",
             "--retry", "2", "--max-filesize", str(signed_cache.MAX_FILE_BYTES), url],
            capture_output=True, check=False,
        )
        if response.returncode:
            _publication_failure(f"HTTPS readback {name}", response, os.environ)
        result[field] = response.stdout.decode("utf-8")
    return result


def sign_and_publish_manifest(
    *,
    kind: str,
    system: str,
    attr: str,
    rev: str,
    store_path: str,
    key_path: Path,
    crt_path: Path,
    chain_path: Path,
    root_ca_file: Path,
    expected_subject: str,
    cache_url: str,
    s3_env: Mapping[str, str] | None = None,
    dry_run_dir: Path | None = None,
    verify_url: str | None = None,
) -> Path | str:
    if kind not in ("os", "home"):
        die(f"invalid channel kind: {kind!r}")
    if not SYSTEM_RE.fullmatch(system) or not REV_RE.fullmatch(rev):
        die(f"invalid system ({system!r}) or rev ({rev!r})")
    if not ATTR_RE.fullmatch(attr) or ".." in attr:
        die(f"invalid attr: {attr!r}")
    if not signed_cache.STORE_PATH_RE.fullmatch(store_path):
        die(f"invalid store path: {store_path!r}")

    expected = {
        "schemaVersion": 1,
        "attr": attr,
        "system": system,
        "rev": rev,
        "storePath": store_path,
    }
    manifest = {
        **expected,
        "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    rel_dir = f"{kind}-channels/{system}/{attr}/{rev}"

    with tempfile.TemporaryDirectory(prefix="ks-publish-sign.") as td:
        tmp = Path(td)
        manifest_file = tmp / "manifest.json"
        sig_bin = tmp / "manifest.sig.bin"

        def verify(publication: dict[str, str]) -> None:
            for field in _PUBLICATION_FILES:
                if not isinstance(publication.get(field), str) or not publication[field]:
                    die(f"missing {field} for {rel_dir}")
            payload = json.loads(
                publication["manifest"], object_pairs_hook=signed_cache._reject_duplicate_json_keys,
            )
            if not isinstance(payload, dict) or any(
                payload.get(key) != value for key, value in expected.items()
            ):
                die(f"conflicting immutable publication for {rel_dir}")
            timestamp = payload.get("timestamp")
            if not isinstance(timestamp, str) or not signed_cache.RFC3339_RE.fullmatch(timestamp):
                die(f"invalid manifest timestamp for {rel_dir}")
            manifest_file.write_text(publication["manifest"], encoding="utf-8")
            sig_bin.write_bytes(signed_cache._decode_signature(publication["signature"].encode()))
            signed_cache._verify_x509_chain(
                manifest_path=manifest_file,
                sig_bin_path=sig_bin,
                cert_bytes=publication["certificate"].encode(),
                chain_bytes=publication["chain"].encode(),
                root_ca_path=root_ca_file,
                allowed_subjects=[f"CN={expected_subject}"],
                allowed_san_uris=[],
                work_dir=tmp,
            )

        if dry_run_dir is not None:
            dest_dir = dry_run_dir / rel_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            out_ref = dest_dir / "manifest.json"

            def get(name: str) -> bytes | None:
                try:
                    return (dest_dir / name).read_bytes()
                except FileNotFoundError:
                    return None

            def put(name: str, data: bytes, content_type: str, *, immutable: bool) -> bool:
                # Stage on the destination filesystem so publish is atomic.
                with tempfile.NamedTemporaryFile(dir=dest_dir, delete=False) as file:
                    staged = Path(file.name)
                    file.write(data)
                try:
                    if immutable:
                        (dest_dir / name).hardlink_to(staged)
                    else:
                        staged.replace(dest_dir / name)
                except FileExistsError:
                    return False
                finally:
                    staged.unlink(missing_ok=True)
                return True
        else:
            get, put = _s3_publication_io(cache_url, rel_dir, s3_env or {}, tmp)
            out_ref = f"{cache_url}/{rel_dir}/manifest.json"

        def verify_committed(manifest_bytes: bytes) -> None:
            publication = {"manifest": manifest_bytes.decode("utf-8")}
            for field, (name, _) in _PUBLICATION_FILES.items():
                if field != "manifest":
                    sidecar = get(name)
                    if sidecar is None:
                        die(f"missing {name} for {rel_dir}")
                    publication[field] = sidecar.decode("utf-8")
            verify(publication)

        existing = get("manifest.json")
        if existing is not None:
            verify_committed(existing)
        else:
            manifest_file.write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", str(key_path),
                 "-out", str(sig_bin), str(manifest_file)],
                check=True,
            )
            publication = {
                "manifest": manifest_file.read_text(encoding="utf-8"),
                "signature": base64.b64encode(sig_bin.read_bytes()).decode("ascii") + "\n",
                "certificate": crt_path.read_text(encoding="utf-8"),
                "chain": chain_path.read_text(encoding="utf-8"),
            }
            verify(publication)

            # Match the fleet publisher's reservation format. Every writer
            # replays the same signed bytes even after a failed upload or race.
            if not put("publication.json", json.dumps(publication).encode(), "application/json", immutable=True):
                reserved = get("publication.json")
                if reserved is None:
                    die(f"publication reservation unavailable for {rel_dir}; retry")
                publication = json.loads(reserved)
                verify(publication)

            for field in ("signature", "certificate", "chain"):
                name, content_type = _PUBLICATION_FILES[field]
                put(name, publication[field].encode(), content_type, immutable=False)
            if not put("manifest.json", publication["manifest"].encode(), "application/json", immutable=True):
                committed = get("manifest.json")
                if committed is None:
                    die(f"manifest commit unavailable for {rel_dir}; retry")
                verify_committed(committed)

        if verify_url is not None:
            verify(_read_back_publication(verify_url, rel_dir))
        return out_ref


def _s3_nix_target_url(cache_url: str, signing_key_file: Path) -> str:
    parsed = urllib.parse.urlparse(cache_url)
    bucket = parsed.path.strip("/").split("/")[0]
    return (
        f"s3://{bucket}?endpoint={parsed.netloc}&scheme={parsed.scheme}"
        f"&region=us-east-1&addressing-style=path&compression=zstd"
        f"&parallel-compression=false&multipart-upload=true&secret-key={signing_key_file}"
    )


def _pinned_flake_ref(flake: Path, rev: str) -> str:
    root = Path(subprocess.check_output(
        ["git", "-C", str(flake), "rev-parse", "--show-toplevel"], text=True,
    ).rstrip("\n")).resolve()
    params = {"rev": rev}
    relative_flake = flake.resolve().relative_to(root)
    if relative_flake != Path("."):
        params["dir"] = relative_flake.as_posix()
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"git+{root.as_uri()}?{query}"


def _eval_flake_output(flake_ref: str, attr: str) -> str:
    try:
        result = subprocess.run(
            ["nix", "eval", "--raw", "--no-write-lock-file", f"{flake_ref}#{attr}.outPath"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        die(f"nix eval {attr}.outPath failed:\n{(exc.stderr or '').strip()}")
    return result.stdout


def _build_flake_attr(
    flake: Path,
    attr: str,
    *,
    label: str,
    ci: bool,
    source_store: str | None = None,
    retry_delays: Sequence[int] = _BUILD_RETRY_DELAYS,
) -> str:
    store_args = ["--store", source_store] if source_store else []
    cmd = ["nix", "build", *store_args, "--no-link", "--no-write-lock-file", "--print-out-paths", f"{flake}#{attr}"]
    for delay in (*retry_delays, None):
        try:
            with _progress(label, ci=ci):
                res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            paths = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            if not paths:
                die(f"nix build {attr} returned no store path")
            return paths[-1]
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            if _AUTH_NIX_ERROR_RE.search(stderr):
                die(f"nix build {attr} failed (git/input authentication denied):\n{stderr}")
            if (
                delay is not None
                and _TRANSIENT_NIX_ERROR_RE.search(stderr)
                and not _SANDBOX_BUILD_FAIL_RE.search(stderr)
            ):
                note(f"transient fetch failure building {attr}; retrying in {delay}s")
                if delay > 0:
                    time.sleep(delay)
                continue
            die(f"nix build {attr} failed:\n{stderr}")
    raise AssertionError("unreachable")


def _publish_nix_closures(
    closures: Sequence[str],
    *,
    cache_url: str,
    trusted_public_keys: Sequence[str],
    creds: Mapping[str, str],
    work_dir: Path,
    source_store: str | None = None,
) -> None:
    env = {
        **os.environ,
        "AWS_ACCESS_KEY_ID": creds["AWS_ACCESS_KEY_ID"],
        "AWS_SECRET_ACCESS_KEY": creds["AWS_SECRET_ACCESS_KEY"],
        "AWS_EC2_METADATA_DISABLED": "true",
        "XDG_CACHE_HOME": str(work_dir / "nix-cache-verify"),
    }
    env.pop("NIX_CACHE_SIGNING_KEY", None)
    from_args = ["--from", source_store] if source_store else []
    key_file = work_dir / "nix-signing-key"
    try:
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as key:
            os.fchmod(key.fileno(), 0o600)
            key.write(creds["NIX_CACHE_SIGNING_KEY"])
        target = _s3_nix_target_url(cache_url, key_file)
        subprocess.run(["nix", "copy", *from_args, "--to", target, *closures], env=env, check=True)
    finally:
        key_file.unlink(missing_ok=True)

    note(f"verifying {len(closures)} Nix closure(s) in the cache")
    subprocess.run(
        [
            "nix",
            "store",
            "verify",
            "--store",
            cache_url,
            "--option",
            "http2",
            "false",
            "--option",
            "http-connections",
            "4",
            "--option",
            "trusted-public-keys",
            " ".join(trusted_public_keys),
            "--recursive",
            "--no-contents",
            "--sigs-needed",
            "1",
            *closures,
        ],
        env=env,
        check=True,
    )


def _git_head_rev(flake: Path, allow_dirty: bool) -> str:
    if not allow_dirty:
        st = subprocess.run(["git", "-C", str(flake), "status", "--porcelain"], capture_output=True, text=True, check=True)
        if st.stdout.strip():
            die("working tree is dirty; commit and push first (or pass --dry-run-dir)")
    rev = subprocess.check_output(["git", "-C", str(flake), "rev-parse", "HEAD"], text=True).strip()
    if not REV_RE.match(rev):
        die(f"unexpected git HEAD rev: {rev!r}")
    return rev


def cmd_publish(args: Sequence[str], resolve_flake: Any) -> int:
    parser = argparse.ArgumentParser(
        prog="ks publish",
        description="Build, push Nix closures to the fleet S3 cache, and publish OpenBao/YubiKey-signed OS & Home channel manifests (zero SOPS).",
    )
    parser.add_argument("--host", action="append", default=[], help="Target specific fleet host(s) (repeatable; default: all hosts in fleet-trust.json)")
    parser.add_argument("--no-home", action="store_true", help="Skip Home Manager channel targets")
    parser.add_argument("--extra-attr", action="append", default=[], help="Extra flake attr to build and push to the S3 Nix cache (repeatable)")
    parser.add_argument("--signer", choices=("openbao", "yubikey"), default=None, help="Manifest signing backend (default: openbao)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show full manifest URLs or local paths")
    parser.add_argument("--ci", action="store_true", help="Use Forgejo Actions OIDC instead of interactive Kanidm OIDC")
    parser.add_argument("--days", type=int, default=None, help="Leaf cert validity in days for --signer yubikey (default: 30)")
    parser.add_argument(
        "--prebuilt-closure", metavar="FLAKE_ATTR=STORE_PATH", action="append", default=[],
        help="Reuse a realized closure that matches the Git revision (repeatable)",
    )
    parser.add_argument(
        "--source-store", metavar="URI", default=os.environ.get("NIX_BUILDER_STORE"),
        help="Nix store for building, checking and copying closures (default: NIX_BUILDER_STORE or the default Nix store)",
    )
    readback = parser.add_mutually_exclusive_group()
    readback.add_argument(
        "--verify-url", metavar="HTTPS_CACHE_URL",
        help="Override the public HTTPS URL for manifest readback (default: fleet-trust.json cache)",
    )
    readback.add_argument(
        "--skip-verify", action="store_true", help="Skip public HTTPS manifest readback",
    )
    parser.add_argument("--skip-nix-copy", action="store_true", help="Skip uploading NARs to S3 (publish signed manifests only)")
    parser.add_argument("--build-only", action="store_true", help="Build selected fleet closures only (no OpenBao auth, S3 upload, or signing)")
    parser.add_argument("--json", dest="json_output", action="store_true", help="With --build-only, print realized attr->storePath mapping as JSON to stdout")
    parser.add_argument("--dry-run-dir", type=Path, default=None, help="Write signed manifests locally instead of S3 and verify offline")
    parser.add_argument("--rev", default="", help="Expected 40-hex git HEAD revision (default: git rev-parse HEAD)")
    parsed = parser.parse_args(list(args))

    if parsed.json_output and not parsed.build_only:
        parser.error("--json requires --build-only")
    if parsed.build_only and (
        parsed.dry_run_dir is not None
        or parsed.skip_nix_copy
        or parsed.verify_url is not None
        or parsed.skip_verify
        or parsed.signer is not None
        or parsed.days is not None
    ):
        parser.error("--build-only cannot be combined with publishing, verification, or signing flags")
    if parsed.verify_url is not None and parsed.dry_run_dir is not None:
        parser.error("--verify-url requires remote publication")
    signer = parsed.signer or "openbao"
    days = 30 if parsed.days is None else parsed.days

    flake: Path = resolve_flake()
    cfg = load_publish_config(flake)
    verify_url = None
    if not parsed.build_only and not parsed.skip_verify and parsed.dry_run_dir is None:
        verify_url = cfg.cache_url if parsed.verify_url is None else parsed.verify_url
        url = urllib.parse.urlsplit(verify_url)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
            parser.error("manifest readback requires an HTTPS cache base URL")
    if not parsed.build_only and not cfg.root_ca_file.is_file():
        die(f"missing root CA bundle: {cfg.root_ca_file}")

    target_hosts = tuple(parsed.host) if parsed.host else cfg.hosts
    unknown = [h for h in target_hosts if h not in cfg.hosts]
    if unknown:
        die(f"unknown fleet host(s) not in fleet-trust.json: {', '.join(unknown)}")

    home_targets = () if parsed.no_home else cfg.home_targets
    allow_dirty = (
        (parsed.build_only or parsed.dry_run_dir is not None)
        and not parsed.ci
        and not parsed.rev
        and not parsed.prebuilt_closure
    )
    rev = _git_head_rev(flake, allow_dirty=allow_dirty)
    if parsed.rev and parsed.rev != rev:
        parser.error("--rev must match git HEAD")

    extra_attrs: list[tuple[str, str]] = []
    for extra in parsed.extra_attr:
        normalized = extra.strip().removeprefix(".#").strip()
        if not normalized:
            parser.error(f"invalid --extra-attr target: {extra!r}")
        extra_attrs.append((extra, normalized))

    build_targets = [
        ("OS", host, f"nixosConfigurations.{host}.config.system.build.toplevel")
        for host in target_hosts
    ] + [
        ("Home", target, f'homeConfigurations."{target}".activationPackage')
        for target in home_targets
    ] + [
        ("extra", raw, norm) for raw, norm in extra_attrs
    ]
    known_attrs = {attr for _, _, attr in build_targets}
    prebuilt = {}
    for mapping in parsed.prebuilt_closure:
        attr, separator, path = mapping.partition("=")
        attr = attr.removeprefix(".#")
        if not separator or attr not in known_attrs or attr in prebuilt:
            parser.error(f"invalid or duplicate --prebuilt-closure target: {attr!r}")
        if not signed_cache.STORE_PATH_RE.fullmatch(path):
            parser.error(f"invalid --prebuilt-closure store path: {path!r}")
        prebuilt[attr] = path
    if prebuilt:
        flake_ref = _pinned_flake_ref(flake, rev)
        for attr, path in prebuilt.items():
            expected = _eval_flake_output(flake_ref, attr)
            if path != expected:
                parser.error(
                    f"--prebuilt-closure for {attr!r} does not match revision {rev}: "
                    f"expected {expected!r}, got {path!r}"
                )
        store_args = ["--store", parsed.source_store] if parsed.source_store else []
        subprocess.run(
            ["nix", "path-info", *store_args, "--recursive", *dict.fromkeys(prebuilt.values())],
            stdout=subprocess.DEVNULL, check=True,
        )

    if not parsed.build_only and signer == "openbao" and not cfg.openbao_url:
        die("OpenBao URL not configured (set fleet-trust.json publish.openbaoUrl or OPENBAO_URL)")

    mode = (
        "build only (--build-only)" if parsed.build_only
        else "dry run (write signed manifests locally)" if parsed.dry_run_dir is not None
        else "manifests only (--skip-nix-copy)" if parsed.skip_nix_copy
        else "publish to cache"
    )
    note(f"{mode} · {rev[:8]}")

    os_paths: dict[str, str] = {}
    home_paths: dict[str, str] = {}
    channel_paths = {"OS": os_paths, "Home": home_paths}
    built_by_attr: dict[str, str] = {}
    all_closures: list[str] = []
    for index, (kind, target, attr) in enumerate(build_targets, start=1):
        store_path = prebuilt.get(attr)
        if store_path is None:
            store_path = _build_flake_attr(
                flake,
                attr,
                label=f"build {index}/{len(build_targets)} {kind} {target}",
                ci=parsed.ci,
                source_store=parsed.source_store,
            )
        elif parsed.ci or parsed.verbose:
            note(f"reuse {index}/{len(build_targets)} {kind} {target}")
        all_closures.append(store_path)
        built_by_attr[attr] = store_path
        if kind in channel_paths:
            channel_paths[kind][target] = store_path

    note(f"{len(all_closures)} closures ready")
    if parsed.build_only:
        if parsed.json_output:
            print(json.dumps({"rev": rev, "closures": built_by_attr}, indent=2, sort_keys=True))
        else:
            for attr, store_path in built_by_attr.items():
                print(f"{attr}={store_path}")
        return 0

    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="ks-publish.") as td:
        work = Path(td)
        with ExitStack() as signing_session:
            need_nix_key = not parsed.skip_nix_copy
            creds = {}
            if parsed.dry_run_dir is None:
                required = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]
                if need_nix_key:
                    required.append("NIX_CACHE_SIGNING_KEY")
                creds = {name: os.environ.get(name, "") for name in required}
                if not all(creds.values()):
                    if not cfg.openbao_url:
                        die("OpenBao URL not configured (set fleet-trust.json publish.openbaoUrl or OPENBAO_URL)")
                    with _openbao_session(cfg, ci=parsed.ci) as token:
                        creds = load_cache_creds_from_openbao(
                            cfg.openbao_url, token, cfg.kv_path, need_nix_signing_key=need_nix_key,
                        )

            if not parsed.skip_nix_copy and parsed.dry_run_dir is None:
                note(f"publishing {len(all_closures)} signed Nix closure(s) to {cfg.cache_url}")
                _publish_nix_closures(
                    all_closures,
                    cache_url=cfg.cache_url,
                    trusted_public_keys=cfg.trusted_public_keys,
                    creds=creds,
                    work_dir=work,
                    source_store=parsed.source_store,
                )

            elif parsed.verbose or parsed.ci:
                reason = "dry run" if parsed.dry_run_dir is not None else "--skip-nix-copy"
                note(f"skipping Nix cache upload and verification ({reason})")

            note(f"signing with {signer}")
            certs: dict[str, tuple[Path, Path, Path]] = {}
            if signer == "openbao":
                # The CI JWT session is short-lived. Authenticate after copying and verifying NARs.
                token = signing_session.enter_context(_openbao_session(cfg, ci=parsed.ci))
                if os_paths:
                    certs["os"] = issue_openbao_leaf(
                        cfg.openbao_url,
                        token,
                        pki_role=cfg.os_pki_role,
                        common_name=cfg.os_channel_subject,
                        root_ca_file=cfg.root_ca_file,
                        work_dir=work,
                        prefix="os",
                    )
                if home_paths:
                    certs["home"] = issue_openbao_leaf(
                        cfg.openbao_url,
                        token,
                        pki_role=cfg.home_pki_role,
                        common_name=cfg.home_channel_subject,
                        root_ca_file=cfg.root_ca_file,
                        work_dir=work,
                        prefix="home",
                    )
            else:
                helper = Path(__file__).resolve().parents[1] / "sign-channel-leaf"
                if not helper.is_file():
                    die("break-glass --signer yubikey requires the installed Linux ks package (sign-channel-leaf)")
                specs: list[str] = []
                if os_paths:
                    specs.extend(["--spec", f"os={cfg.os_channel_subject}"])
                if home_paths:
                    specs.extend(["--spec", f"home={cfg.home_channel_subject}"])
                subprocess.run(
                    [
                        str(helper),
                        "--root-bundle",
                        str(cfg.root_ca_file),
                        "--out-dir",
                        str(work),
                        "--days",
                        str(days),
                        *specs,
                    ],
                    check=True,
                )
                if os_paths:
                    certs["os"] = (work / "os.key", work / "os.crt", work / "os.chain")
                if home_paths:
                    certs["home"] = (work / "home.key", work / "home.crt", work / "home.chain")

            manifests = [
                ("os", "OS", target, path) for target, path in os_paths.items()
            ] + [
                ("home", "Home", target, path) for target, path in home_paths.items()
            ]
            manifest_total = len(manifests)
            try:
                for index, (kind, label, target, store_path) in enumerate(manifests, start=1):
                    key_p, crt_p, chain_p = certs[kind]
                    with _progress(f"manifest {index}/{manifest_total} {label} {target}", ci=parsed.ci):
                        out_ref = sign_and_publish_manifest(
                            kind=kind,
                            system=cfg.system,
                            attr=target,
                            rev=rev,
                            store_path=store_path,
                            key_path=key_p,
                            crt_path=crt_p,
                            chain_path=chain_p,
                            root_ca_file=cfg.root_ca_file,
                            expected_subject=cfg.os_channel_subject if kind == "os" else cfg.home_channel_subject,
                            cache_url=cfg.cache_url,
                            s3_env=creds,
                            dry_run_dir=parsed.dry_run_dir,
                            verify_url=verify_url,
                        )
                    if parsed.verbose:
                        note(f"verified {label} manifest: {out_ref}")
            finally:
                for key_p, _, _ in certs.values():
                    key_p.unlink(missing_ok=True)

    result = "wrote locally" if parsed.dry_run_dir is not None else "published"
    noun = "manifest" if manifest_total == 1 else "manifests"
    note(f"verified and {result} {manifest_total} {noun} · {rev[:8]}")
    return 0


def publish_prebuilt_os(
    repo_root: Path, closures: Mapping[str, str], revision: str, *, stderr: TextIO
) -> None:
    """Reuse the signed publisher with ambient credentials, without browser login."""
    trust_path = repo_root / "fleet-trust.json"
    if not trust_path.is_file():
        return
    trust = json.loads(trust_path.read_text(encoding="utf-8"))
    if not trust.get("cache") or not (trust.get("publish") or {}).get("osChannelSubject"):
        return
    token = os.environ.get("VAULT_TOKEN") or os.environ.get("BAO_TOKEN")
    runner_oidc = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL") and os.environ.get(
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN"
    )
    if not (token or runner_oidc):
        print("ks: cache publication skipped (no noninteractive OpenBao credentials)", file=stderr, flush=True)
        return

    args = ["--no-home", "--rev", revision]
    for host, path in closures.items():
        args.extend((
            "--host", host,
            "--prebuilt-closure", f"nixosConfigurations.{host}.config.system.build.toplevel={path}",
        ))
    # cmd_publish sets a private umask for its files. Restore it for update and hooks.
    previous_umask = os.umask(0o077)
    try:
        cmd_publish(args, lambda: repo_root)
    finally:
        os.umask(previous_umask)
