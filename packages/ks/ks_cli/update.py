"""End-to-end `ks update` command orchestrator (stdlib-only Python).

Owns CLI parsing, root guard, repo sync, zero-Nix host/fleet planning,
preview/review (`--diff`, `--review`), signed operator-fleet 2PC
(`ks_cli.operator_plan`), upfront held sudo sessions (`ks_cli.sudo_session`),
and local/remote NixOS activation.

Consumer flakes may optionally provide a narrow integration module at
`<flake>/lib/ks_update/integration.py` exporting `get_integration()` to plug in
consumer-specific fingerprinting, signed service bundles, receipt recording,
preview diffing, CI waiting, and post-activation hooks without duplicating the
updater or signed workflow. Hooks called after approval receive
KS_UPDATE_WALK_AWAY=1 and must not open interactive authentication prompts.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, TextIO

from ks_cli import approval_handoff, flow_metrics, heartbeat, operator_plan, preflight, publish, signed_cache
from ks_cli.remote_terminal import is_headless_linux_terminal, is_remote_ssh_session
from ks_cli.sudo_session import SudoSessionManager

UpdateMode = Literal["switch", "boot", "test", "build"]
ReviewMode = Literal["none", "rules", "llm"]

DEFAULT_OPERATOR_CLIENT = "/run/current-system/sw/bin/ks-operator-fleet"
SYSTEM_FLAKE_FILE = Path("/run/current-system/keystone-system-flake")
HOST_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
STORE_PATH_RE = re.compile(r"^/nix/store/[a-z0-9]{32}-nixos-system-[a-zA-Z0-9._+-]+$")

NIX_OFFLINE_ARGS = (
    "--offline",
    "--no-write-lock-file",
    "--option",
    "builders",
    "",
    "--option",
    "substitute",
    "false",
    "--max-jobs",
    "0",
)

REMOTE_ACTIVATE_SCRIPT = """\
set -euo pipefail
closure=$1
mode=$2
stream_logs=${3:-0}
"$closure/sw/bin/ks-dotfiles-preflight"
if [[ -x "$closure/sw/bin/ks-dotfiles-test-guard" ]]; then
  if [[ $mode == test ]]; then
    "$closure/sw/bin/ks-dotfiles-test-guard" arm
  else
    "$closure/sw/bin/ks-dotfiles-test-guard" disarm
  fi
fi
j_pid=""
cleanup_journal() {
  if [[ -n "${j_pid:-}" ]]; then
    kill "$j_pid" 2>/dev/null || true
    wait "$j_pid" 2>/dev/null || true
    j_pid=""
  fi
}
trap cleanup_journal EXIT
if [[ "$stream_logs" == "1" ]] && command -v journalctl >/dev/null 2>&1; then
  journalctl -u ks-dev-activation.service -n 0 -f --no-pager -o cat >&2 2>/dev/null &
  j_pid=$!
fi
rc=0
systemctl reset-failed ks-dev-activation.service 2>/dev/null || true
systemd-run --unit=ks-dev-activation --collect --wait \
  --service-type=exec --property=StandardOutput=journal --property=StandardError=journal \
  --setenv="PATH=$closure/sw/bin:/run/current-system/sw/bin" \
  "$(command -v nixos-rebuild)" "$mode" --no-reexec --store-path "$closure" || rc=$?
cleanup_journal
if [[ "$rc" != 0 ]]; then
  command -v journalctl >/dev/null 2>&1 &&
    journalctl -u ks-dev-activation.service -n 40 --no-pager -o cat >&2 2>/dev/null || true
  if [[ $mode == test && -x "$closure/sw/bin/ks-dotfiles-test-guard" ]]; then
    "$closure/sw/bin/ks-dotfiles-test-guard" restore
  fi
  exit "$rc"
fi
"""

USAGE = """\
Usage: ks update [OPTIONS] [HOSTS...]
       ks update --client [--build] [--offline] [--force] [--dry-run]
                          [--home-flake REF | --debug terminal|desktop]

Plans OS and optional consumer service layers for each target host, then runs
only required layers in dependency order (OS first, services second).

Options:
  --host NAME         Explicit fleet target, including hosts named client
  --flake PATH        Consumer flake path (default: /run/current-system/keystone-system-flake)
  --dev               Use the local tree as is: no pull, no lock refresh
  --lock              Relock inputs for a standalone flake
  --switch            Override fleet policy and activate immediately
  --boot              Stage the OS layer for next boot if needed
  --test              Build and test-activate the OS (never recorded)
  --build             Build the OS closure only (no activation, no services)
  --hardware-key-ssh  Require direct FIDO2 SSH for an unenrolled fleet
  --offline           Sign local main with cached inputs and reachable targets only
  --no-publish-cache  Skip automatic cache publication of new OS closures
  --prepare           Warm enrolled fleet builds and copies without approval or activation
  --signed-plan       One signed OS and service approval (default on enrolled fleets)
  --remote-signature  Read a signed fleet plan signature over fd 3/4 (headless signer)
  --os-only           Skip service layers and post-activation enrollment hooks
  --services-only     Apply only pending service changes on the service host, skipping OS
  --sudo              Use normal SSH and upfront sudo instead of signed/FIDO2 paths
  --wait-ci           Wait for an in-flight CI build before building locally
  --local-build       Skip waiting for an in-flight CI build on HEAD
  --check-auth        Check the selected access path without building or deploying
  --dry-run           Run read-only preflight checks and print the plan; mutates nothing
  --json              Emit machine-readable flow timing and preflight diagnostics JSON to stdout
  --diff              Preview closure, unit, and service changes without switching
  --review            With --diff, run non-blocking deterministic security review
  --review-llm        With --diff, also request advisory LLM review over sanitized facts
  --force             Run every layer even if unchanged
  --verbose, -v       Show full NixOS build, copy, and activation output (quiet by default)
  --dirty             Accepted for compatibility
  --store-path PATH   Activate a pre-built closure (recovery; skips pull and services)
  -h, --help          Show this help
  -- EXTRA_ARGS...    Extra arguments forwarded to `nix build`

HOSTS may be comma-separated (host1,host2), space-separated, or `fleet`.
Default: pull origin/main and update enrolled hosts using fleet-trust.json modes
with hardware-signed approval. Use --switch or --boot to override.
--dev, --test and --store-path default to the local host.
--dry-run and --diff use the current checkout without pulling.
"""


class CliUsageError(Exception):
    """Raised on invalid CLI flags or flag combinations (exit code 2)."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class CliHelpRequested(Exception):
    """Raised when -h/--help is passed (exit code 0)."""


@dataclass(frozen=True, slots=True)
class HostPlan:
    os_needed: bool
    os_reason: str
    os_fingerprint: str = ""
    svc_supported: bool = False
    svc_components: tuple[str, ...] = ()
    svc_tree: str | None = None
    svc_fingerprints: Mapping[str, str] = field(default_factory=dict)
    svc_reasons: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Config:
    flake: Path | None
    mode: UpdateMode
    explicit_switch: bool
    dev_mode: bool
    relock: bool
    dry_run: bool
    check_auth: bool
    prepare_only: bool
    hardware_key_ssh: bool
    explicit_fido: bool
    ordinary_ssh: bool
    os_only: bool
    services_only: bool
    signed_plan: bool
    remote_signature: bool
    offline: bool
    local_build: bool
    wait_ci: bool
    preview: bool
    review_mode: ReviewMode
    force: bool
    verbose: bool
    store_path: str
    raw_hosts: tuple[str, ...]
    extra_args: tuple[str, ...]
    headless_fallback_notice: bool = False
    json_output: bool = False
    no_publish_cache: bool = False


class DefaultIntegration:
    """Host-agnostic default integration for flakes without consumer extensions."""

    fleet: str | None = None
    service_host: str | None = None
    nix_cache_args: tuple[str, ...] = ()

    def plan_hosts(
        self,
        repo_root: Path,
        targets: Sequence[tuple[str, str, str, str]],
        *,
        os_only: bool,
        services_only: bool,
        force: bool,
        store_path: str,
        state_dir: str | None,
    ) -> dict[str, HostPlan]:
        del repo_root, os_only, state_dir
        plans: dict[str, HostPlan] = {}
        for host, mode, _current, _staged in targets:
            if services_only:
                plans[host] = HostPlan(os_needed=False, os_reason="services-only")
            elif store_path:
                plans[host] = HostPlan(os_needed=True, os_reason="store-path")
            elif force:
                plans[host] = HostPlan(os_needed=True, os_reason="forced")
            elif mode in ("build", "test"):
                plans[host] = HostPlan(os_needed=True, os_reason=f"{mode}-mode")
            else:
                plans[host] = HostPlan(os_needed=True, os_reason="default")
        return plans

    def record_os(
        self,
        repo_root: Path,
        host: str,
        *,
        fingerprint: str,
        mode: str,
        closure: str,
        state_dir: str | None,
    ) -> None:
        del repo_root, host, fingerprint, mode, closure, state_dir

    def forget_os(self, host: str, *, state_dir: str | None) -> None:
        del host, state_dir

    def package_services(self, repo_root: Path, revision: str) -> list[Any]:
        del repo_root, revision
        raise operator_plan.OperatorPlanError(
            "ks: signed services require a consumer service bundle provider"
        )

    def on_signed_applied(
        self,
        repo_root: Path,
        host: str,
        target: operator_plan.HostTarget,
        closure: str | None,
        *,
        plan: HostPlan,
        state_dir: str | None,
        stderr: TextIO,
    ) -> None:
        del repo_root, host, target, closure, plan, state_dir, stderr

    def has_local_services(self, host: str) -> bool:
        """Report pending local work after planning and after any apply callback."""
        return False

    def apply_local_services(self, repo_root: Path, host: str, *, stderr: TextIO) -> None:
        """Apply pending consumer services using operator-side credentials."""

    def apply_service_component(
        self,
        repo_root: Path,
        host: str,
        component: str,
        *,
        fingerprint: str,
        force: bool,
        state_dir: str | None,
    ) -> None:
        del repo_root, host, component, fingerprint, force, state_dir
        raise RuntimeError("ks: service component apply requires a consumer service integration")

    def preview_services(
        self,
        repo_root: Path,
        host: str,
        components: Sequence[str],
        *,
        force: bool,
        run_cmd: Callable[[Sequence[str]], int],
    ) -> int:
        del repo_root, host, components, force, run_cmd
        return 0

    def review_preview(
        self,
        repo_root: Path,
        capture_path: Path,
        exit_code: int,
        *,
        review_mode: str,
    ) -> int:
        del repo_root, capture_path, exit_code, review_mode
        return 0

    def publish_closures(
        self,
        repo_root: Path,
        closures: Mapping[str, str],
        revision: str,
        *,
        stderr: TextIO,
    ) -> None:
        """Publish clean, newly built OS closures when noninteractive credentials exist."""
        publish.publish_prebuilt_os(repo_root, closures, revision, stderr=stderr)

    def wait_for_ci(self, repo_root: Path, revision: str) -> int:
        del repo_root, revision
        return 0

    def progress_helper(self, repo_root: Path) -> Path | None:
        del repo_root
        return None

    def pre_remote_activate(
        self,
        repo_root: Path,
        host: str,
        target: str,
        ssh_opts: Sequence[str],
    ) -> None:
        del repo_root, host, target, ssh_opts

    def post_update(
        self,
        repo_root: Path,
        *,
        local_host: str,
        local_mode: str,
        switched_local: bool,
        ran_local: bool,
        dry_run: bool,
        force: bool,
        os_only: bool,
    ) -> None:
        del repo_root, local_host, local_mode, switched_local, ran_local, force
        if not os_only and not dry_run:
            print_flux_status()


def print_flux_status() -> None:
    """Print read-only Flux status on clusters where `flux` is installed."""
    if shutil.which("flux") is None:
        return
    print("\nCluster · Flux Read-Only Status", flush=True)
    try:
        oci = subprocess.run(
            ["flux", "get", "sources", "oci", "-A", "--no-header"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        ks_out = subprocess.run(
            ["flux", "get", "kustomizations", "-A", "--no-header"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if oci.returncode == 0 and ks_out.returncode == 0:
            if oci.stdout.strip():
                print(oci.stdout.rstrip(), flush=True)
            if ks_out.stdout.strip():
                print(ks_out.stdout.rstrip(), flush=True)
        else:
            print("  (flux status unavailable)", flush=True)
    except subprocess.TimeoutExpired:
        print("  (flux status unavailable)", flush=True)


class _IntegrationAdapter:
    """Forwards defined hooks to a consumer integration, falling back to defaults."""

    def __init__(self, inner: Any, fallback: DefaultIntegration) -> None:
        self._inner = inner
        self._fallback = fallback

    def __getattr__(self, name: str) -> Any:
        if hasattr(self._inner, name):
            return getattr(self._inner, name)
        # Preserve the distinction between an absent pending-work hook and
        # a consumer that explicitly reports no pending local work.
        if name in ("has_local_services", "apply_local_services"):
            raise AttributeError(name)
        return getattr(self._fallback, name)


def load_integration(repo_root: Path) -> Any:
    """Load optional narrow consumer integration from `<repo>/lib/ks_update/integration.py`."""
    default = DefaultIntegration()
    integration_file = repo_root / "lib/ks_update/integration.py"
    if not integration_file.is_file():
        return default
    # Never write __pycache__ into the consumer checkout (clean-main invariant).
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(
            "_ks_consumer_integration", str(integration_file)
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"ks: failed to load consumer integration: {integration_file}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if getattr(module, "KS_UPDATE_API", None) != 1:
            raise RuntimeError(f"ks: incompatible update integration in {integration_file}. Use the flake's pinned ks.")
        factory = getattr(module, "get_integration", None)
        if callable(factory):
            return _IntegrationAdapter(factory(), default)
        raise RuntimeError(f"ks: {integration_file} must define get_integration()")
    finally:
        sys.dont_write_bytecode = prev_dont_write


def resolve_flake_path(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve() if explicit.exists() else explicit
    if SYSTEM_FLAKE_FILE.is_file():
        try:
            text = SYSTEM_FLAKE_FILE.read_text(encoding="utf-8").strip()
            if text:
                p = Path(text)
                return p.resolve() if p.exists() else p
        except OSError:
            pass
    raise CliUsageError("ks: no consumer flake found. Pass --flake PATH.", exit_code=1)


def parse_args(
    argv: Sequence[str],
    *,
    explicit_flake: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin_isatty: bool | None = None,
    system_name: str | None = None,
    geteuid: Callable[[], int] = os.geteuid,
) -> Config:
    """Parse and validate `ks update` CLI arguments into an immutable Config."""
    env_map = os.environ if env is None else env
    if stdin_isatty is None:
        try:
            stdin_isatty = sys.stdin.isatty()
        except Exception:
            stdin_isatty = False
    sys_name = platform.system() if system_name is None else system_name

    flake: Path | None = Path(explicit_flake) if explicit_flake else None
    mode: UpdateMode = "switch"
    explicit_switch = False
    dev_mode = False
    relock = False
    dry_run = False
    check_auth = False
    prepare_only = False
    hardware_key_ssh = False
    explicit_fido = False
    ordinary_ssh = False
    os_only = False
    services_only = False
    signed_plan = False
    remote_signature = False
    offline = False
    no_publish_cache = False
    local_build = False
    wait_ci = False
    preview = False
    review_mode: ReviewMode = "none"
    force = False
    verbose = False
    json_output = False
    store_path = ""
    raw_hosts: list[str] = []
    extra_args: list[str] = []

    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg in ("-h", "--help"):
            raise CliHelpRequested()
        elif arg == "--host":
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                raise CliUsageError("ks: --host requires a hostname")
            raw_hosts.append(argv[i + 1])
            i += 2
            continue
        elif arg == "--flake":
            if i + 1 >= n:
                raise CliUsageError("ks: --flake requires a path")
            flake = Path(argv[i + 1])
            i += 2
            continue
        elif arg == "--dev":
            dev_mode = True
            relock = False
        elif arg == "--lock":
            dev_mode = False
            relock = True
        elif arg == "--build":
            mode = "build"
        elif arg == "--boot":
            mode = "boot"
        elif arg == "--switch":
            explicit_switch = True
            mode = "switch"
        elif arg == "--test":
            mode = "test"
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--check-auth":
            check_auth = True
        elif arg == "--prepare":
            prepare_only = True
            signed_plan = True
        elif arg == "--hardware-key-ssh":
            hardware_key_ssh = True
            explicit_fido = True
        elif arg == "--sudo":
            ordinary_ssh = True
        elif arg == "--wait-ci":
            wait_ci = True
        elif arg == "--local-build":
            local_build = True
        elif arg == "--os-only":
            os_only = True
        elif arg == "--services-only":
            services_only = True
        elif arg == "--signed-plan":
            signed_plan = True
        elif arg == "--remote-signature":
            remote_signature = True
            signed_plan = True
        elif arg == "--offline":
            offline = True
            signed_plan = True
        elif arg == "--no-publish-cache":
            no_publish_cache = True
        elif arg == "--diff":
            preview = True
        elif arg == "--review":
            review_mode = "rules"
        elif arg == "--review-llm":
            review_mode = "llm"
        elif arg == "--force":
            force = True
        elif arg in ("--verbose", "-v"):
            verbose = True
        elif arg == "--json":
            json_output = True
        elif arg == "--dirty":
            pass  # Compatibility only. Local edits require --dev.
        elif arg == "--store-path":
            if i + 1 >= n:
                raise CliUsageError("ks: --store-path requires a path")
            store_path = argv[i + 1]
            i += 2
            continue
        elif arg == "--":
            extra_args.extend(argv[i + 1 :])
            break
        elif arg.startswith("-"):
            raise CliUsageError(
                f"ks: unknown option: {arg} (pass nix build flags after --)"
            )
        else:
            raw_hosts.append(arg)
        i += 1

    # Fail closed: never allow running `ks update` directly as root (no root bypass).
    if geteuid() == 0:
        raise CliUsageError(
            "ks: do not run 'ks update' as root or with sudo. "
            "Run as your normal user; it prompts for approval automatically.",
            exit_code=1,
        )

    # Auto-detect interactive remote SSH or headless Linux terminals (e.g. mobile SSH)
    # where no local USB security key is attached, unless hardware-key/signed-plan
    # mode or --dev was explicitly requested.
    headless_fallback_notice = False
    is_remote_ssh = is_remote_ssh_session(env_map)
    is_headless_linux = is_headless_linux_terminal(env_map, system_name=sys_name)
    if (
        not ordinary_ssh
        and not explicit_fido
        and not signed_plan
        and not prepare_only
        and not offline
        and not remote_signature
        and not dev_mode
        and stdin_isatty
        and (is_remote_ssh or is_headless_linux)
    ):
        ordinary_ssh = True
        headless_fallback_notice = True

    if prepare_only:
        if (
            check_auth
            or wait_ci
            or remote_signature
            or dry_run
            or offline
            or ordinary_ssh
            or hardware_key_ssh
            or preview
            or dev_mode
            or os_only
            or services_only
            or mode != "switch"
            or explicit_switch
            or bool(store_path)
            or bool(extra_args)
        ):
            raise CliUsageError("ks: use --prepare alone with optional targets")

    if os_only:
        if dev_mode:
            raise CliUsageError("ks: --os-only requires the locked configuration")
        if not ordinary_ssh:
            if (
                hardware_key_ssh
                or mode != "switch"
                or explicit_switch
                or preview
                or bool(store_path)
                or bool(extra_args)
            ):
                raise CliUsageError(
                    "ks: signed --os-only requires default switch mode without "
                    "--hardware-key-ssh, --boot, --build, --test, --diff, --store-path or extra flags"
                )
            signed_plan = True

    if services_only:
        if (
            os_only
            or check_auth
            or offline
            or hardware_key_ssh
            or local_build
            or mode != "switch"
            or explicit_switch
            or preview
            or bool(store_path)
            or bool(extra_args)
            or dev_mode
            or len(raw_hosts) > 1
        ):
            raise CliUsageError(
                "ks: --services-only targets the service host alone in default switch mode (signed or --sudo)"
            )
        if not ordinary_ssh:
            signed_plan = True

    if signed_plan and not prepare_only and not offline:
        if (
            ordinary_ssh
            or hardware_key_ssh
            or mode != "switch"
            or explicit_switch
            or preview
            or bool(store_path)
            or dev_mode
            or bool(extra_args)
        ):
            raise CliUsageError(
                "ks: signed plans require default switch mode on main without "
                "--sudo, --hardware-key-ssh, --boot, --build, --test, --diff, --store-path or extra flags"
            )

    if hardware_key_ssh and ordinary_ssh:
        raise CliUsageError("ks: choose either --hardware-key-ssh or --sudo")

    if check_auth:
        if (
            dry_run
            or wait_ci
            or preview
            or local_build
            or bool(store_path)
            or mode != "switch"
            or bool(extra_args)
        ):
            raise CliUsageError("ks: use --check-auth alone with optional targets")
        force = True

    if json_output and not dry_run:
        raise CliUsageError("ks: --json is currently supported with --dry-run")

    if review_mode != "none" and not preview:
        raise CliUsageError("ks: --review/--review-llm requires --diff")

    if preview:
        if dry_run or mode != "switch" or bool(store_path) or bool(extra_args):
            raise CliUsageError(
                "ks: --diff requires switch mode without --dry-run, --store-path or extra build flags"
            )
        dry_run = True
        extra_args = ["--no-write-lock-file"]

    if offline:
        if (
            dev_mode
            or wait_ci
            or ordinary_ssh
            or local_build
            or hardware_key_ssh
            or mode != "switch"
            or explicit_switch
            or preview
            or dry_run
            or bool(store_path)
            or bool(extra_args)
        ):
            raise CliUsageError(
                "ks: --offline requires a signed OS update or authentication check"
            )

    return Config(
        flake=flake,
        mode=mode,
        explicit_switch=explicit_switch,
        dev_mode=dev_mode,
        relock=relock,
        dry_run=dry_run,
        check_auth=check_auth,
        prepare_only=prepare_only,
        hardware_key_ssh=hardware_key_ssh,
        explicit_fido=explicit_fido,
        ordinary_ssh=ordinary_ssh,
        os_only=os_only,
        services_only=services_only,
        signed_plan=signed_plan,
        remote_signature=remote_signature,
        offline=offline,
        local_build=local_build,
        wait_ci=wait_ci,
        preview=preview,
        review_mode=review_mode,
        force=force,
        verbose=verbose,
        store_path=store_path,
        raw_hosts=tuple(raw_hosts),
        extra_args=tuple(extra_args),
        headless_fallback_notice=headless_fallback_notice,
        json_output=json_output,
        no_publish_cache=no_publish_cache,
    )


def warn(msg: str) -> None:
    print(f"Warning: {msg}", file=sys.stderr, flush=True)


def _local_hostname() -> str:
    env_host = os.environ.get("HOSTNAME")
    if env_host:
        return env_host
    try:
        res = subprocess.run(["hostname"], capture_output=True, text=True, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return socket.gethostname()


def _coerce_host_plan(raw: Any) -> HostPlan:
    if isinstance(raw, HostPlan):
        return raw
    if isinstance(raw, Mapping):
        return HostPlan(
            os_needed=bool(raw.get("os_needed", True)),
            os_reason=str(raw.get("os_reason", "default")),
            os_fingerprint=str(raw.get("os_fingerprint", "")),
            svc_supported=bool(raw.get("svc_supported", False)),
            svc_components=tuple(raw.get("svc_components") or ()),
            svc_tree=raw.get("svc_tree"),
            svc_fingerprints=dict(raw.get("svc_fingerprints") or {}),
            svc_reasons=dict(raw.get("svc_reasons") or {}),
        )
    raise TypeError(f"ks: invalid host plan object from integration: {type(raw)!r}")


def _timings_path(state_dir: str | None) -> Path | None:
    override = os.environ.get("KS_TIMINGS_JSONL")
    if override is not None:
        cleaned = override.strip()
        return Path(cleaned) if cleaned else None
    if state_dir:
        return Path(state_dir) / "timings.jsonl"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state) if (xdg_state and Path(xdg_state).is_absolute()) else (Path.home() / ".local/state")
    return base / "ks/timings.jsonl"


def _append_timing_receipt(
    record: Mapping[str, Any],
    state_dir: str | None = None,
    *,
    path: Path | None = None,
) -> None:
    """Best-effort append of a compact JSONL timing receipt (never breaks `ks update`)."""
    target = path if path is not None else _timings_path(state_dir)
    if target is None:
        return
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(str(target), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                return
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


_CONSUMER_HOOK_LOCK = threading.RLock()


class UpdateRunner:
    """Stateful execution engine for a single `ks update` invocation."""

    def __init__(
        self,
        cfg: Config,
        *,
        local_host: str | None = None,
        integration: Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo_root = resolve_flake_path(cfg.flake)
        self.operator_client = os.environ.get("KS_OPERATOR_CLIENT") or DEFAULT_OPERATOR_CLIENT
        self.state_dir = os.environ.get("KS_UPDATE_STATE_DIR") or None
        self.local_host = local_host or _local_hostname()
        self._explicit_integration = integration
        self.integration: Any = integration if integration is not None else DefaultIntegration()
        self._inventory: dict[str, dict[str, Any]] | None = None
        self.fleet = False
        self.signed_plan = cfg.signed_plan
        self.hardware_key_ssh = cfg.hardware_key_ssh
        self.fido_identity = ""
        self.hosts: list[str] = []
        self.modes: dict[str, str] = {}
        self.plans: dict[str, HostPlan] = {}
        self.current_systems: dict[str, str] = {}
        self.closures: dict[str, str] = {}
        # Only authenticated channel hits for this invocation, never local build outputs.
        self._signed_os_closures: dict[str, str] = {}
        self._realized_signed_os_closures: set[str] = set()
        self._new_closures: dict[str, str] = {}
        self._walk_away = False
        self._relock_pending = False
        self._run_started = time.monotonic()
        self.revision = ""
        self.fleet_name = ""

        self.sudo = SudoSessionManager()
        self._acquired_sudo_hosts: set[str] = set()
        self._acquired_local_sudo = False
        self._socket_dir: Path | None = None
        self._ssh_setup_lock = threading.Lock()
        self._socket_targets: dict[str, str] = {}
        self._build_dir: Path | None = None
        self._journal_proc: subprocess.Popen[bytes] | None = None
        self._temp_dirs: list[Path] = []
        self._remote_gcroots: list[tuple[str, str]] = []
        self._nix_args: list[str] = []
        self._phase_s: dict[str, float | None] = {
            "planMs": 0.0,
            "ciWaitMs": 0.0,
            "buildMs": 0.0,
            "activateMs": 0.0,
            "approvalReadyMs": None,
            "authHandoffMs": None,
            "approvalSignMs": None,
            "approvalVerifiedMs": None,
            "approvalAcceptedMs": None,
            "publishCacheMs": 0.0,
        }
        self.flow = flow_metrics.FlowTracker()
        self._deferred_eligible: bool = False
        self._dry_run_hosts: dict[str, dict[str, Any]] = {}
        self._active_phase: list[list[Any]] = []
        self._cache_misses: set[str] = set()
        self._enrolled: bool = False

    def _record_milestone(self, name: str) -> None:
        self.flow.mark_milestone(name)
        elapsed = max(0.0, time.monotonic() - self._run_started)
        if name == "approvalReady" and self._phase_s["approvalReadyMs"] is None:
            self._phase_s["approvalReadyMs"] = elapsed
        elif name == "authHandoff" and self._phase_s["authHandoffMs"] is None:
            self._phase_s["authHandoffMs"] = elapsed
        elif name == "signed":
            handoff_t = self._phase_s["authHandoffMs"]
            self._phase_s["approvalSignMs"] = (
                max(0.0, elapsed - handoff_t) if handoff_t is not None else elapsed
            )
        elif name == "approvalVerified":
            self._phase_s["approvalVerifiedMs"] = elapsed

    @contextmanager
    def _time_phase(self, key: str) -> Iterator[None]:
        """Stack-aware phase timer that pauses outer phases so wall time is never double-counted."""
        if self._active_phase and self._active_phase[-1][0] == key:
            yield
            return
        now = time.monotonic()
        if self._active_phase:
            outer = self._active_phase[-1]
            self._phase_s[outer[0]] = (self._phase_s[outer[0]] or 0.0) + max(0.0, now - outer[1])
        frame = [key, now]
        self._active_phase.append(frame)
        try:
            yield
        finally:
            end = time.monotonic()
            self._phase_s[key] = (self._phase_s[key] or 0.0) + max(0.0, end - frame[1])
            self._active_phase.pop()
            if self._active_phase:
                self._active_phase[-1][1] = end

    def _approval_ready(self) -> None:
        if self._phase_s["approvalReadyMs"] is None:
            self._phase_s["approvalReadyMs"] = time.monotonic() - self._run_started

    def _approval_accepted(self) -> None:
        self._phase_s["approvalAcceptedMs"] = time.monotonic() - self._run_started
        self._walk_away = not self.cfg.check_auth

    def _git_head(self) -> str:
        try:
            res = subprocess.run(
                ["git", "-C", str(self.repo_root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            return res.stdout.strip() if res.returncode == 0 else ""
        except OSError:
            return ""

    def cleanup(self) -> None:
        self._stop_journal_follower()
        for host, dir_path in list(self._remote_gcroots):
            if self._socket_dir is not None and host in self._socket_targets:
                target = self._socket_targets[host]
                sock = str(self._socket_dir / f"{host}.sock")
                try:
                    chk = subprocess.run(
                        ["ssh", "-S", sock, "-O", "check", target],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                        check=False,
                    )
                    if chk.returncode == 0:
                        subprocess.run(
                            [
                                "ssh",
                                "-S",
                                sock,
                                "-o",
                                "ControlMaster=no",
                                "-o",
                                "BatchMode=yes",
                                "-o",
                                "ConnectTimeout=5",
                                target,
                                "rm",
                                "-rf",
                                "--",
                                dir_path,
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5,
                            check=False,
                        )
                except (OSError, subprocess.SubprocessError):
                    pass
        self._remote_gcroots.clear()
        self.sudo.close_owned()
        if self._socket_dir is not None:
            for host, target in list(self._socket_targets.items()):
                subprocess.run(
                    ["ssh", "-S", str(self._socket_dir / f"{host}.sock"), "-O", "exit", target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            self._socket_dir = None
        if self._build_dir is not None:
            shutil.rmtree(self._build_dir, ignore_errors=True)
            self._build_dir = None
        for td in self._temp_dirs:
            shutil.rmtree(td, ignore_errors=True)
        self._temp_dirs.clear()

    def _stop_journal_follower(self) -> None:
        if self._journal_proc is not None:
            try:
                self._journal_proc.terminate()
                self._journal_proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._journal_proc.kill()
                except OSError:
                    pass
            self._journal_proc = None

    def _host_inventory(self) -> dict[str, dict[str, Any]]:
        if self._inventory is None:
            inventory = getattr(self.integration, "host_inventory", None)
            hosts_file = self.repo_root / "hosts.nix"
            if inventory is not None:
                self._inventory = inventory(self.repo_root)
            elif hosts_file.is_file():
                command = [
                    "nix", "eval", "--json", "--impure", "--file", str(hosts_file), "--apply",
                    'builtins.mapAttrs (_: host: builtins.intersectAttrs '
                    '{ deploy = null; hostPublicKey = null; sshTarget = null; hostname = null; region = null; } host)',
                ]
                if self.cfg.offline:
                    command.append("--offline")
                self._inventory = json.loads(subprocess.check_output(command, text=True))
            else:
                self._inventory = {}
        return self._inventory

    def _load_fleet_trust(self) -> dict[str, Any]:
        trust_path = self.repo_root / "fleet-trust.json"
        try:
            data = json.loads(trust_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"ks: cannot read fleet trust policy {trust_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"ks: fleet trust policy must be a JSON object: {trust_path}")
        return data

    def _sync_repo(self) -> None:
        cfg = self.cfg
        if cfg.offline or cfg.store_path or cfg.dev_mode or cfg.dry_run:
            return
        branch = subprocess.check_output(
            ["git", "-C", str(self.repo_root), "branch", "--show-current"], text=True
        ).strip()
        status = subprocess.check_output(
            ["git", "-C", str(self.repo_root), "status", "--porcelain"], text=True
        )
        if branch != "main" or status.strip():
            print(
                "ks: expected a clean main checkout; use --dev for local changes",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"Pulling {self.repo_root}", flush=True)
        pull = subprocess.run(
            ["git", "-C", str(self.repo_root), "pull", "--ff-only", "--quiet", "origin", "main"],
            check=False,
        )
        head = subprocess.check_output(
            ["git", "-C", str(self.repo_root), "rev-parse", "HEAD"], text=True
        ).strip()
        fetch_head_res = subprocess.run(
            ["git", "-C", str(self.repo_root), "rev-parse", "FETCH_HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if (
            pull.returncode != 0
            or fetch_head_res.returncode != 0
            or head != fetch_head_res.stdout.strip()
        ):
            print(
                f"ks: could not fast-forward {self.repo_root}; "
                "commit/stash changes or pass --dev for local state",
                file=sys.stderr,
            )
            sys.exit(1)
        self.revision = head

    def _resolve_targets_and_modes(self) -> None:
        cfg = self.cfg
        service_host = getattr(self.integration, "service_host", None)

        raw_hosts = list(cfg.raw_hosts)
        if cfg.services_only:
            if not service_host:
                print("ks: --services-only is not supported by this flake", file=sys.stderr)
                sys.exit(2)
            if raw_hosts and raw_hosts[0] != service_host:
                print(
                    f"ks: --services-only targets {service_host} alone in default switch mode (signed or --sudo)",
                    file=sys.stderr,
                )
                sys.exit(2)
            raw_hosts = [service_host]
        elif not raw_hosts:
            if cfg.dev_mode or cfg.mode == "test" or cfg.store_path:
                raw_hosts = [self.local_host]
            else:
                raw_hosts = ["fleet"]

        hosts: list[str] = []
        for token in raw_hosts:
            if token.startswith(",") or token.endswith(",") or ",," in token:
                print(f"ks: malformed host list: {token}", file=sys.stderr)
                sys.exit(2)
            for part in token.split(","):
                if not part:
                    continue
                if part == "fleet":
                    self.fleet = True
                    inventory = self._host_inventory()
                    if inventory or (self.repo_root / "hosts.nix").is_file():
                        requires_pin = getattr(self.integration, "require_fleet_host_pin", False)
                        hosts.extend(
                            name for name, host in sorted(inventory.items())
                            if host.get("deploy", True) and (not requires_pin or host.get("hostPublicKey"))
                        )
                    elif cfg.offline:
                        raise RuntimeError("ks: no local fleet inventory for offline update")
                    else:
                        out = subprocess.check_output(
                            [
                                "nix",
                                "eval",
                                "--no-write-lock-file",
                                "--json",
                                f"{self.repo_root}#nixosConfigurations",
                                "--apply",
                                "builtins.attrNames",
                            ],
                            text=True,
                        )
                        hosts.extend(json.loads(out))
                else:
                    hosts.append(part)

        if not hosts or (cfg.store_path and (self.fleet or len(hosts) != 1)):
            print(
                "ks: no targets or ambiguous recovery closure (specify one host)",
                file=sys.stderr,
            )
            sys.exit(2)
        self.hosts = hosts

        trust = self._load_fleet_trust()
        trust_modes = trust.get("modes") if isinstance(trust.get("modes"), dict) else {}
        enrolled = trust.get("operatorApproval") is True
        self._enrolled = enrolled
        self.fleet_name = str(
            trust.get("fleet") or getattr(self.integration, "fleet", None) or self.repo_root.name
        )

        if self.signed_plan:
            self.fleet = True
        if (
            not cfg.ordinary_ssh
            and not self.hardware_key_ssh
            and not cfg.dev_mode
            and cfg.mode == "switch"
            and not cfg.explicit_switch
            and not cfg.preview
            and not cfg.store_path
            and not cfg.extra_args
            and enrolled
        ):
            missing_modes = [h for h in self.hosts if trust_modes.get(h) not in ("switch", "boot")]
            if missing_modes:
                raise RuntimeError(f"ks: missing or invalid fleet modes for {', '.join(missing_modes)}")
            self.fleet = True
            self.signed_plan = True

        if self.signed_plan:
            client_ok = cfg.dry_run or (
                os.path.isfile(self.operator_client) and os.access(self.operator_client, os.X_OK)
            )
            if (
                cfg.store_path
                or not self.fleet
                or cfg.ordinary_ssh
                or self.hardware_key_ssh
                or cfg.dev_mode
                or cfg.mode != "switch"
                or cfg.explicit_switch
                or cfg.preview
                or cfg.extra_args
                or not client_ok
                or trust.get("operatorApproval") is not True
            ):
                print(
                    "ks: signed OS plans require an enrolled fleet, main checkout and configured modes. "
                    "Use --sudo explicitly for operator recovery.",
                    file=sys.stderr,
                )
                sys.exit(2)
            self.revision = subprocess.check_output(
                ["git", "-C", str(self.repo_root), "rev-parse", "HEAD"], text=True
            ).strip()
        elif enrolled and not (cfg.dry_run or cfg.check_auth or cfg.mode == "build"):
            if not cfg.ordinary_ssh:
                raise RuntimeError("ks: unsigned activation on an enrolled fleet requires explicit --sudo. Remove --hardware-key-ssh if set.")
        elif self.fleet and trust_modes and not cfg.ordinary_ssh:
            self.hardware_key_ssh = True

        for host in self.hosts:
            if not HOST_NAME_RE.fullmatch(host) or host in self.modes:
                print(f"ks: invalid or duplicate host {host}", file=sys.stderr)
                sys.exit(2)
            self.modes[host] = cfg.mode
            if cfg.mode == "switch" and not cfg.explicit_switch:
                if host in trust_modes:
                    tm = trust_modes[host]
                    if tm in ("switch", "boot"):
                        self.modes[host] = tm
                    else:
                        print(f"ks: invalid fleet mode '{tm}' for {host}", file=sys.stderr)
                        sys.exit(1)
                elif self.fleet and (trust_modes or self.signed_plan):
                    print(f"ks: missing fleet mode for {host}", file=sys.stderr)
                    sys.exit(1)

    def select_operator_key(self, *, announce: bool = False) -> str:
        """Select the single connected Keystone FIDO2 SSH key handle via `ssh -G`."""
        if not self.fido_identity:
            self.fido_identity = operator_plan.select_connected_operator_key()
            if announce:
                print(
                    f"ks: using connected key {Path(self.fido_identity).name}. Follow PIN and touch prompts.",
                    file=sys.stderr,
                    flush=True,
                )
        return self.fido_identity

    def _ssh_setup(self, host: str) -> tuple[str, list[str]]:
        with self._ssh_setup_lock:
            return self._ssh_setup_locked(host)

    def _ssh_setup_locked(self, host: str) -> tuple[str, list[str]]:
        parsed = self._host_inventory().get(host, {})
        target = str(parsed.get("sshTarget") or parsed.get("hostname") or host)
        host_key = str(parsed.get("hostPublicKey") or "")

        if self._socket_dir is None:
            self._socket_dir = Path(tempfile.mkdtemp(prefix="ks-ssh."))
        self._socket_targets[host] = target
        ssh_opts = [
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._socket_dir / f'{host}.sock'}",
            "-o",
            "ControlPersist=4h",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=6",
        ]
        if self.signed_plan:
            if not host_key:
                raise RuntimeError(f"ks: missing host pin for {host}")
            ssh_opts.extend(
                [
                    "-o",
                    "ForwardAgent=no",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "PreferredAuthentications=publickey",
                    "-o",
                    "PubkeyAcceptedAlgorithms=ssh-ed25519-cert-v01@openssh.com,ecdsa-sha2-nistp256-cert-v01@openssh.com,ssh-ed25519,ecdsa-sha2-nistp256",
                ]
            )
        if self._walk_away and not self.signed_plan:
            ssh_opts.extend(["-o", "BatchMode=yes"])
        if self.hardware_key_ssh:
            if not host_key:
                raise RuntimeError(f"ks: missing pinned SSH host key for {host}")
            if not self.cfg.explicit_fido:
                self.select_operator_key(announce=True)
            ssh_opts.extend(
                [
                    "-o",
                    "IdentityAgent=none",
                    "-o",
                    "IdentitiesOnly=yes",
                    "-o",
                    "PreferredAuthentications=publickey",
                    "-o",
                    "PubkeyAcceptedAlgorithms=sk-ssh-ed25519@openssh.com,sk-ecdsa-sha2-nistp256@openssh.com",
                    "-o",
                    "ForwardAgent=no",
                ]
            )
            if self.fido_identity:
                ssh_opts.extend(["-i", self.fido_identity])
        if host_key:
            known_hosts = self._socket_dir / f"{host}.known_hosts"
            known_hosts.write_text(f"{target} {host_key}\n", encoding="utf-8")
            ssh_opts.extend(
                [
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    f"UserKnownHostsFile={known_hosts}",
                    "-o",
                    "GlobalKnownHostsFile=/dev/null",
                ]
            )
        return target, ssh_opts

    def _read_current_system(self, host: str) -> str:
        if host == self.local_host:
            link = os.environ.get("KS_CURRENT_SYSTEM_LINK") or "/run/current-system"
            try:
                res = os.path.realpath(link) if os.path.exists(link) or os.path.islink(link) else ""
                if os.path.islink(link):
                    res = subprocess.run(
                        ["readlink", "-f", link], capture_output=True, text=True, check=False
                    ).stdout.strip()
            except OSError:
                res = ""
            return res or "unknown"
        target, ssh_opts = self._ssh_setup(host)
        strict = (self.hardware_key_ssh or self.signed_plan) and not self.cfg.dry_run
        probe_timeout: int | None = None if self.hardware_key_ssh else 15
        try:
            proc = subprocess.run(
                ["ssh", *ssh_opts, target, "readlink", "-f", "/run/current-system"],
                capture_output=True,
                text=True,
                check=False,
                timeout=probe_timeout,
            )
        except subprocess.TimeoutExpired:
            if strict:
                print(
                    f"ks: timed out probing {host} ({target}) via SSH after {probe_timeout}s",
                    file=sys.stderr,
                    flush=True,
                )
                sys.exit(1)
            return "unknown"
        if strict and proc.returncode != 0:
            stderr_text = (proc.stderr or "").strip()
            err = stderr_text.splitlines()[0] if stderr_text else f"exit {proc.returncode}"
            print(f"ks: failed to reach {host} ({target}) via SSH: {err}", file=sys.stderr, flush=True)
            sys.exit(1)
        return proc.stdout.strip() or "unknown"

    def _read_staged_system(self, host: str) -> str:
        if host == self.local_host:
            link = os.environ.get("KS_SYSTEM_PROFILE_LINK") or "/nix/var/nix/profiles/system"
            proc = subprocess.run(
                ["readlink", "-e", link], capture_output=True, text=True, check=False
            )
            return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"
        target, ssh_opts = self._ssh_setup(host)
        strict = (self.hardware_key_ssh or self.signed_plan) and not self.cfg.dry_run
        probe_timeout: int | None = None if self.hardware_key_ssh else 15
        try:
            proc = subprocess.run(
                ["ssh", *ssh_opts, target, "readlink", "-e", "/nix/var/nix/profiles/system"],
                capture_output=True,
                text=True,
                check=False,
                timeout=probe_timeout,
            )
        except subprocess.TimeoutExpired:
            if strict:
                print(
                    f"ks: timed out probing {host} ({target}) via SSH after {probe_timeout}s",
                    file=sys.stderr,
                    flush=True,
                )
                sys.exit(1)
            return "unknown"
        if strict and proc.returncode != 0:
            stderr_text = (proc.stderr or "").strip()
            err = stderr_text.splitlines()[0] if stderr_text else f"exit {proc.returncode}"
            print(f"ks: failed to reach {host} ({target}) via SSH: {err}", file=sys.stderr, flush=True)
            sys.exit(1)
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"

    def _read_generations(self, host: str) -> tuple[str, str]:
        cfg = self.cfg
        mode = self.modes[host]
        if cfg.services_only or cfg.store_path:
            return "", ""
        current = self._read_current_system(host) if mode == "switch" or cfg.preview else ""
        staged = self._read_staged_system(host) if mode == "boot" else ""
        return current, staged

    def _compute_plans(self) -> None:
        cfg = self.cfg
        # Pre-initialize shared inventory and SSH control socket directory before
        # fanning out parallel workers so threads never race on `_socket_dir`.
        remote_hosts = [h for h in self.hosts if h != self.local_host]
        if remote_hosts:
            self._host_inventory()
            if self._socket_dir is None:
                self._socket_dir = Path(tempfile.mkdtemp(prefix="ks-ssh."))
            if not cfg.json_output:
                print(
                    f"Probing {len(remote_hosts)} remote host(s): {', '.join(remote_hosts)}...",
                    file=sys.stderr,
                    flush=True,
                )

        generations = operator_plan.run_parallel(self.hosts, self._read_generations)
        targets_info: list[tuple[str, str, str, str]] = []
        for host, (current, staged) in generations.items():
            self.current_systems[host] = current
            targets_info.append((host, self.modes[host], current or "unknown", staged or "unknown"))

        raw_plans = self.integration.plan_hosts(
            self.repo_root,
            targets_info,
            os_only=cfg.os_only,
            services_only=cfg.services_only,
            force=cfg.force,
            store_path=cfg.store_path,
            state_dir=self.state_dir,
        )

        for host, mode, _cur, _stg in targets_info:
            plan = _coerce_host_plan(raw_plans[host])
            os_needed = plan.os_needed
            os_reason = plan.os_reason
            svc_supported = plan.svc_supported
            svc_components = tuple(plan.svc_components)

            if cfg.services_only:
                os_needed = False
                os_reason = "services-only"
            if cfg.store_path:
                os_needed = True
                os_reason = "store-path"
            if cfg.os_only or cfg.check_auth or cfg.offline:
                svc_supported = False
            if (
                cfg.os_only
                or cfg.check_auth
                or cfg.offline
                or cfg.store_path
                or mode in ("build", "test")
            ):
                svc_components = ()

            eff_plan = HostPlan(
                os_needed=os_needed,
                os_reason=os_reason,
                os_fingerprint=plan.os_fingerprint,
                svc_supported=svc_supported,
                svc_components=svc_components,
                svc_tree=plan.svc_tree,
                svc_fingerprints=plan.svc_fingerprints,
                svc_reasons=plan.svc_reasons,
            )
            self.plans[host] = eff_plan

            os_summary = (
                f"{mode} ({eff_plan.os_reason})"
                if eff_plan.os_needed
                else f"skip ({eff_plan.os_reason})"
            )
            summary = f"os={os_summary}"
            if eff_plan.svc_supported:
                svc_str = (
                    f"apply ({','.join(eff_plan.svc_components)})"
                    if eff_plan.svc_components
                    else "skip"
                )
                summary += f", services={svc_str}"
            if self._has_local_services(host):
                summary += ", local services eligible"
            if cfg.check_auth:
                summary = "checking authentication only"
            print(f"=== {host}: {summary} ===", file=sys.stderr, flush=True)
            if (
                cfg.dry_run
                and not cfg.preview
                and not cfg.check_auth
                and eff_plan.svc_supported
                and eff_plan.svc_components
            ):
                reasons_str = ", ".join(
                    f"{c}: {eff_plan.svc_reasons.get(c, 'unknown')}"
                    for c in eff_plan.svc_components
                )
                print(f"  service reasons: {reasons_str}", file=sys.stderr, flush=True)

    def _has_local_services(self, host: str) -> bool:
        cfg = self.cfg
        if (
            cfg.os_only
            or cfg.offline
            or cfg.check_auth
            or cfg.prepare_only
            or cfg.store_path
            or self.modes[host] != "switch"
            or not callable(getattr(self.integration, "apply_local_services", None))
        ):
            return False
        pending = getattr(self.integration, "has_local_services", None)
        if callable(pending):
            return pending(host)
        # API 1 consumers with only the apply hook decide whether work is
        # pending inside that hook. It must be safe to call after another hook.
        return self.plans[host].svc_supported

    def _consumer_hook(self, hook: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if not self._walk_away:
            return hook(*args, **kwargs)

        # Preserve the original hook API while giving Python and child processes EOF.
        # Serialize process-global stdin/fd0/environ mutation across worker threads
        # (RLock allows nested hooks on the same thread without deadlocking).
        settings = {"KS_UPDATE_WALK_AWAY": "1", "GIT_TERMINAL_PROMPT": "0"}
        with _CONSUMER_HOOK_LOCK:
            previous = {key: os.environ.get(key) for key in settings}
            stdin = sys.stdin
            with open(os.devnull, encoding="utf-8") as unattended:
                saved_fd = os.dup(0)
                try:
                    os.dup2(unattended.fileno(), 0)
                    os.environ.update(settings)
                    sys.stdin = unattended
                    return hook(*args, **kwargs)
                finally:
                    sys.stdin = stdin
                    os.dup2(saved_fd, 0)
                    os.close(saved_fd)
                    for key, value in previous.items():
                        if value is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = value

    def _apply_local_services(self, host: str) -> None:
        if self._has_local_services(host):
            if self._walk_away and not self.signed_plan:
                self.sudo.require_local(self.local_host)
            self._consumer_hook(
                self.integration.apply_local_services, self.repo_root, host, stderr=sys.stderr
            )

    def _publish_built_closures(self) -> None:
        cfg = self.cfg
        hook = getattr(self.integration, "publish_closures", None)
        if (
            not self._new_closures or hook is None or cfg.no_publish_cache
            or cfg.offline or cfg.dev_mode or cfg.extra_args or cfg.store_path
        ):
            return
        closures, self._new_closures = self._new_closures, {}
        with self._time_phase("publishCacheMs"):
            revision = signed_cache._resolve_clean_git_rev(self.repo_root)
            if revision is None or revision != self.revision:
                warn("skipping cache publication because the build revision is no longer clean")
                return
            try:
                self._consumer_hook(hook, self.repo_root, closures, revision, stderr=sys.stderr)
            except SystemExit as exc:
                if exc.code not in (1, 2):
                    raise
                warn("cache publication failed; continuing update")
            except Exception:
                warn("cache publication failed; continuing update")

    def _try_signed_os_cache(self, host: str, *, realize: bool = True) -> str | None:
        cfg = self.cfg
        if cfg.dev_mode or cfg.offline or cfg.local_build or cfg.store_path or cfg.extra_args:
            return None
        try:
            path = self._signed_os_closures.get(host)
            if path is None:
                path = signed_cache.resolve_os_closure(
                    repo_root=self.repo_root, host=host, realize=realize
                )
                if path is None:
                    self._cache_misses.add(host)
                    return None
                self._signed_os_closures[host] = path
                self._cache_misses.discard(host)
            elif realize and host not in self._realized_signed_os_closures:
                signed_cache.realize_os_closure(path)
            if realize:
                self._realized_signed_os_closures.add(host)
            return path
        except signed_cache.SignedCacheVerificationError as exc:
            if cfg.dry_run:
                raise  # Preflight records the failure in its structured diagnostics.
            warn(f"{host}: signed OS cache verification failed (fail closed): {exc}")
            sys.exit(1)

    def _build_host(self, host: str) -> str:
        with self._time_phase("buildMs"):
            path = self._build_host_inner(host)
            if path and self._signed_os_closures.get(host) != path:
                self._new_closures[host] = path
            return path

    def _build_host_inner(self, host: str) -> str:
        cached = self._try_signed_os_cache(host)
        if cached is not None:
            return cached
        cmd = [
            "nix",
            "build",
            "--no-link",
            "--print-out-paths",
            "--no-write-lock-file",
            f"{self.repo_root}#nixosConfigurations.{host}.config.system.build.toplevel",
            *self._nix_args,
            *self.cfg.extra_args,
        ]
        print(f"{host}: building OS closure...", file=sys.stderr, flush=True)
        io_options = {"stdin": subprocess.DEVNULL} if self._walk_away else {}
        if self.cfg.verbose:
            res = subprocess.run(cmd, **io_options, stdout=subprocess.PIPE, text=True, check=False)
            if res.returncode != 0:
                sys.exit(res.returncode)
            return res.stdout.strip().splitlines()[-1]

        is_tty = sys.stderr.isatty() and not os.environ.get("CI") and os.environ.get("TERM") != "dumb"
        progress_helper = self.integration.progress_helper(self.repo_root)
        if is_tty and progress_helper is not None and progress_helper.is_file():
            proc = subprocess.Popen(
                [*cmd, "--log-format", "internal-json"],
                **io_options,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            prog = subprocess.Popen(
                [sys.executable, str(progress_helper), "--label", f"Evaluating & building {host}"],
                stdin=proc.stderr,
                stdout=sys.stderr,
                stderr=sys.stderr,
            )
            assert proc.stderr is not None
            proc.stderr.close()
            out_bytes, _ = proc.communicate()
            prog.wait()
            if proc.returncode != 0:
                sys.exit(proc.returncode)
            return out_bytes.decode("utf-8").strip().splitlines()[-1]

        # Non-TTY quiet mode: buffer stderr and surface it only on failure.
        res = subprocess.run(
            cmd, **io_options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False
        )
        if res.returncode != 0:
            if res.stderr:
                sys.stderr.write(res.stderr)
                sys.stderr.flush()
            sys.exit(res.returncode)
        lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
        return lines[-1] if lines else ""

    def _run_nix_checked(self, cmd: Sequence[str], *, env: dict[str, str] | None = None) -> str:
        """Run a Nix command quietly by default, surfacing full stderr on failure."""
        io_options = {"stdin": subprocess.DEVNULL} if self._walk_away else {}
        if self.cfg.verbose:
            return subprocess.check_output(cmd, text=True, env=env, **io_options)
        res = subprocess.run(
            cmd,
            **io_options,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            check=False,
        )
        if res.returncode != 0:
            if res.stderr:
                sys.stderr.write(res.stderr)
                sys.stderr.flush()
            raise subprocess.CalledProcessError(res.returncode, list(cmd), res.stdout, res.stderr)
        return res.stdout

    def _pin_remote_gcroot(self, host: str, target: str, ssh_opts: Sequence[str], path: str) -> None:
        """Pin a freshly copied closure in a private 0700 dir against concurrent nh-clean GC."""
        remote_script = (
            'd=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/ks-update-root.XXXXXX") || exit 1; '
            'chmod 700 "$d"; '
            'if nix build --offline --no-substitute --out-link "$d/root" "$1" >/dev/null 2>&1; '
            'then printf "%s\\n" "$d"; else rm -rf -- "$d"; exit 1; fi'
        )
        remote_cmd = f"sh -c {shlex.quote(remote_script)} _ {shlex.quote(path)}"
        try:
            res = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "ConnectTimeout=5",
                    "-o",
                    "BatchMode=yes",
                    *ssh_opts,
                    target,
                    remote_cmd,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return
        if res.returncode == 0:
            pinned_dir = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
            if re.fullmatch(r"(/run/user/[0-9]+|/tmp)/ks-update-root\.[A-Za-z0-9._-]+", pinned_dir):
                self._remote_gcroots.append((host, pinned_dir))

    def _should_capture_heartbeat(self) -> bool:
        cfg = self.cfg
        if os.environ.get("KS_SKIP_HEARTBEAT") == "1":
            return False
        if (
            cfg.dry_run
            or cfg.preview
            or cfg.check_auth
            or cfg.prepare_only
            or cfg.remote_signature
            or cfg.mode == "build"
        ):
            return False
        if any(self._has_local_services(h) for h in self.hosts):
            return any(self.plans[h].os_needed or self.plans[h].svc_components for h in self.hosts)
        return True

    def _capture_fleet_heartbeats(self) -> dict[str, heartbeat.HostHeartbeat]:
        inventory = self._host_inventory()
        entries: list[dict[str, Any]] = []
        for h in self.hosts:
            region = (inventory.get(h) or {}).get("region")
            entry: dict[str, Any] = {
                "host": h,
                "region": region,
                "mode": self.modes.get(h, self.cfg.mode),
            }
            if h != self.local_host:
                target, ssh_opts = self._ssh_setup(h)
                entry["target"] = target
                entry["ssh_opts"] = ssh_opts
            entries.append(entry)
        return heartbeat.capture_fleet(entries, local_host=self.local_host)

    def _evaluate_one_host(
        self,
        h: str,
        path_info_cmd: Sequence[str],
        existing_drv: str | None,
        *,
        allow_cache: bool,
        realize_cache: bool = True,
    ) -> tuple[str | None, str | None, str]:
        """Resolve signed OS cache or evaluate derivation for a single host (thread-safe)."""
        if allow_cache:
            cached = self._try_signed_os_cache(h, realize=realize_cache)
            if cached is not None:
                return cached, None, cached
        drv = existing_drv
        if not drv:
            print(f"{h}: evaluating OS closure...", file=sys.stderr, flush=True)
            drv = self._run_nix_checked(
                [
                    *path_info_cmd,
                    "--derivation",
                    "--no-update-lock-file",
                    *self._nix_args,
                    f"{self.repo_root}#nixosConfigurations.{h}.config.system.build.toplevel",
                ],
            ).strip()
            assert self._build_dir is not None
            self._run_nix_checked(
                ["nix", "build", "--out-link", str(self._build_dir / f"{h}.drv"), *self._nix_args, drv],
            )
        out_path = subprocess.check_output(
            ["nix-store", "--query", "--outputs", drv],
            text=True,
        ).strip()
        if not out_path.startswith("/nix/store/"):
            raise RuntimeError(f"ks: invalid evaluated closure path for {h}: {out_path}")
        return None, drv, out_path

    def _evaluate_changed_fleet(self, changed_os: Sequence[str]) -> dict[str, str]:
        with self._time_phase("buildMs"):
            return self._evaluate_changed_fleet_inner(changed_os)

    def _evaluate_changed_fleet_inner(self, changed_os: Sequence[str]) -> dict[str, str]:
        if not changed_os:
            return {}
        if self._build_dir is None:
            self._build_dir = Path(tempfile.mkdtemp(prefix="ks-build."))
        cache_build = getattr(self.integration, "cache_build", None)
        cache_build_path = cache_build(self.repo_root) if cache_build else None
        path_info_cmd = (
            [str(cache_build_path), "path-info"]
            if cache_build_path is not None
            else ["nix", "path-info"]
        )
        if not hasattr(self, "_evaluated_drvs"):
            self._evaluated_drvs: dict[str, str] = {}

        def _work(h: str) -> tuple[str | None, str | None, str]:
            return self._evaluate_one_host(
                h, path_info_cmd, self._evaluated_drvs.get(h),
                allow_cache=True, realize_cache=False
            )

        resolved = operator_plan.run_parallel(changed_os, _work)

        outputs: dict[str, str] = {}
        for h in changed_os:
            cached, drv, out_path = resolved[h]
            if cached is not None:
                outputs[h] = cached
            else:
                if drv is not None:
                    self._evaluated_drvs[h] = drv
                outputs[h] = out_path
        return outputs

    def _build_changed_fleet(self, changed_os: Sequence[str] | None = None) -> dict[str, str]:
        with self._time_phase("buildMs"):
            return self._build_changed_fleet_inner(changed_os)

    def _build_changed_fleet_inner(self, changed_os: Sequence[str] | None = None) -> dict[str, str]:
        if changed_os is None:
            changed_os = [h for h in self.hosts if self.plans[h].os_needed]
        if len(changed_os) <= 1 and not getattr(self, "_evaluated_drvs", None):
            return {}
        if self._build_dir is None:
            self._build_dir = Path(tempfile.mkdtemp(prefix="ks-build."))
        cache_build = getattr(self.integration, "cache_build", None)
        cache_build_path = cache_build(self.repo_root) if cache_build else None
        path_info_cmd = (
            [str(cache_build_path), "path-info"]
            if cache_build_path is not None
            else ["nix", "path-info"]
        )
        evaluated_drvs: dict[str, str] = getattr(self, "_evaluated_drvs", {})

        def _work(h: str) -> tuple[str | None, str | None, str]:
            # Keep a previously evaluated miss bound to its approved derivation.
            return self._evaluate_one_host(
                h, path_info_cmd, evaluated_drvs.get(h), allow_cache=(h not in evaluated_drvs)
            )

        resolved = operator_plan.run_parallel(changed_os, _work)

        derivations: dict[str, str] = {}
        drvs: list[str] = []
        built: dict[str, str] = {}
        pending: list[str] = []
        for h in changed_os:
            cached, drv, out_path = resolved[h]
            if cached is not None:
                built[h] = cached
                self.closures[h] = cached
                continue
            if out_path.startswith("/nix/store/") and (
                Path(out_path) / "etc/keystone/operator-fleet.json"
            ).is_file():
                built[h] = out_path
                self.closures[h] = out_path
                continue
            assert drv is not None
            derivations[h] = drv
            drvs.append(f"{drv}^out")
            pending.append(h)

        if not pending:
            return built

        print(f"Building {len(pending)} changed fleet closures...", file=sys.stderr, flush=True)
        build_cmd = [str(cache_build_path)] if cache_build_path is not None else ["nix", "build"]
        raw_results = self._run_nix_checked(
            [
                *build_cmd,
                "--json",
                "--out-link",
                str(self._build_dir / "fleet"),
                *self._nix_args,
                *drvs,
            ],
        )
        items = json.loads(raw_results)
        for h in pending:
            drv = derivations[h]
            matches = [
                item.get("outputs", {}).get("out")
                for item in items
                if isinstance(item, dict) and item.get("drvPath") == drv
            ]
            if (
                len(matches) != 1
                or not isinstance(matches[0], str)
                or not matches[0].startswith("/nix/store/")
            ):
                raise RuntimeError(f"ks: incomplete build result for {h}")
            built[h] = matches[0]
            self.closures[h] = matches[0]
            self._new_closures[h] = matches[0]
        return built

    def _wait_for_ci_if_needed(self) -> None:
        cfg = self.cfg
        if (
            not cfg.wait_ci
            or cfg.dry_run
            or cfg.check_auth
            or cfg.offline
            or cfg.dev_mode
            or cfg.local_build
            or cfg.services_only
            or cfg.store_path
            or cfg.extra_args
        ):
            return
        needed_os = [h for h in self.hosts if self.plans[h].os_needed]
        if not needed_os:
            return
        head_sha = self._git_head()
        # Check signed OS cache BEFORE waiting on CI: if every needed host is
        # already verified and cached for HEAD, skip the CI wait completely.
        hits = operator_plan.run_parallel(
            needed_os, lambda h: self._try_signed_os_cache(h, realize=False)
        )
        if all(hits.values()):
            return
        if head_sha:
            with self._time_phase("ciWaitMs"):
                rc = self.integration.wait_for_ci(self.repo_root, head_sha)
            if rc == 130:
                sys.exit(130)
            after_sha = self._git_head()
            if after_sha and after_sha != head_sha:
                raise RuntimeError(
                    f"ks: checkout revision changed during CI wait ({head_sha[:8]} -> {after_sha[:8]}); re-run ks update"
                )

    def _run_preview(self) -> int:
        cfg = self.cfg
        preview_rc = 0
        capture_failed = False
        capture_dir: Path | None = None
        preview_stdout: Path | None = None
        preview_stderr: Path | None = None
        preview_capture: Path | None = None

        if cfg.review_mode != "none":
            try:
                capture_dir = Path(tempfile.mkdtemp(prefix="ks-preview."))
                os.chmod(capture_dir, 0o700)
                self._temp_dirs.append(capture_dir)
                preview_stdout = capture_dir / "stdout.log"
                preview_stderr = capture_dir / "stderr.log"
                preview_capture = capture_dir / "combined.log"
                for p in (preview_stdout, preview_stderr):
                    p.write_bytes(b"")
                    os.chmod(p, 0o600)
            except OSError:
                warn("could not create temporary capture directory; skipping advisory preview review")
                capture_dir = None
                preview_stdout = None
                preview_stderr = None
                preview_capture = None

        def _run_captured(fn: Callable[[int | None, int | None], int]) -> int:
            nonlocal capture_failed
            if preview_stdout is None or preview_stderr is None:
                return fn(None, None)
            try:
                out_fd = os.open(preview_stdout, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                err_fd = os.open(preview_stderr, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            except OSError:
                capture_failed = True
                return fn(None, None)
            try:
                rc = fn(out_fd, err_fd)
                try:
                    os.write(out_fd, b"\n")
                    os.write(err_fd, b"\n")
                except OSError:
                    capture_failed = True
                return rc
            finally:
                os.close(out_fd)
                os.close(err_fd)

        def _spawn_tee(
            cmd: Sequence[str],
            out_cap: int | None,
            err_cap: int | None,
            *,
            env: dict[str, str] | None = None,
        ) -> int:
            nonlocal capture_failed
            if out_cap is None or err_cap is None:
                return subprocess.run(cmd, env=env, check=False).returncode
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            assert proc.stdout is not None and proc.stderr is not None

            def _pump(src_fd: int, dest_fd: int, cap_fd: int) -> None:
                nonlocal capture_failed
                dest_open = True
                while True:
                    chunk = os.read(src_fd, 65536)
                    if not chunk:
                        break
                    if dest_open:
                        view = memoryview(chunk)
                        try:
                            while view:
                                n = os.write(dest_fd, view)
                                view = view[n:]
                        except BrokenPipeError:
                            dest_open = False
                    if not capture_failed:
                        view = memoryview(chunk)
                        try:
                            while view:
                                n = os.write(cap_fd, view)
                                view = view[n:]
                        except OSError:
                            capture_failed = True

            t1 = threading.Thread(target=_pump, args=(proc.stdout.fileno(), 1, out_cap), daemon=True)
            t2 = threading.Thread(target=_pump, args=(proc.stderr.fileno(), 2, err_cap), daemon=True)
            t1.start()
            t2.start()
            rc = proc.wait()
            t1.join()
            t2.join()
            proc.stdout.close()
            proc.stderr.close()
            return rc

        def _preview_os(host: str, current: str, out_cap: int | None, err_cap: int | None) -> int:
            if not STORE_PATH_RE.fullmatch(current):
                msg = f"{host}: running closure unavailable, cannot preview\n"
                sys.stderr.write(msg)
                sys.stderr.flush()
                if err_cap is not None:
                    try:
                        os.write(err_cap, msg.encode("utf-8"))
                    except OSError:
                        pass
                return 1
            try:
                closure = self._build_host(host)
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else 1
            if not STORE_PATH_RE.fullmatch(closure):
                return 1
            if closure == current:
                msg = f"{host}: running closure matches\n"
                sys.stdout.write(msg)
                sys.stdout.flush()
                if out_cap is not None:
                    try:
                        os.write(out_cap, msg.encode("utf-8"))
                    except OSError:
                        pass
                return 0
            if host == self.local_host:
                rc = _spawn_tee(["nix", "store", "diff-closures", current, closure], out_cap, err_cap)
                if rc != 0:
                    return rc
                return _spawn_tee(
                    ["sudo", f"{closure}/bin/switch-to-configuration", "dry-activate"],
                    out_cap,
                    err_cap,
                )
            target, ssh_opts = self._ssh_setup(host)
            copy_env = {**os.environ, "NIX_SSHOPTS": shlex.join(ssh_opts)}
            rc = _spawn_tee(
                ["nix", "copy", "--substitute-on-destination", *self._nix_args, "--to", f"ssh-ng://{target}", closure],
                out_cap, err_cap, env=copy_env
            )
            if rc != 0:
                return rc
            remote_cmd = (
                f"test \"$(readlink -f /run/current-system)\" = '{current}' "
                f"&& nix store diff-closures '{current}' '{closure}' "
                f"&& sudo '{closure}/bin/switch-to-configuration' dry-activate"
            )
            return _spawn_tee(["ssh", "-t", *ssh_opts, target, remote_cmd], out_cap, err_cap)

        for host in self.hosts:
            plan = self.plans[host]
            if plan.os_needed:
                preview_rc = _run_captured(
                    lambda oc, ec, h=host: _preview_os(h, self.current_systems[h], oc, ec)
                )
                if preview_rc != 0:
                    break
            if plan.svc_supported:
                preview_rc = _run_captured(
                    lambda oc, ec, h=host, comps=plan.svc_components: self.integration.preview_services(
                        self.repo_root,
                        h,
                        comps,
                        force=cfg.force,
                        run_cmd=lambda cmd: _spawn_tee(cmd, oc, ec),
                    )
                )
                if preview_rc != 0:
                    break

        if (
            preview_capture is not None
            and preview_stdout is not None
            and preview_stderr is not None
            and not capture_failed
        ):
            try:
                combined = preview_stderr.read_bytes() + b"\n" + preview_stdout.read_bytes()
                preview_capture.write_bytes(combined)
                os.chmod(preview_capture, 0o600)
            except OSError:
                capture_failed = True

        if preview_capture is not None and capture_failed:
            warn("preview capture was incomplete; skipping advisory preview review")
        elif preview_capture is not None:
            rc = self.integration.review_preview(
                self.repo_root,
                preview_capture,
                preview_rc,
                review_mode=cfg.review_mode,
            )
            if rc != 0:
                warn("advisory preview review failed (non-blocking)")
        return preview_rc

    def _operator_request(self, host: str, payload: Any) -> dict[str, Any]:
        raw_in = json.dumps(payload, separators=(",", ":"))
        if host == self.local_host:
            res = subprocess.run(
                [self.operator_client, "request"],
                input=raw_in,
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            target, ssh_opts = self._ssh_setup(host)
            res = subprocess.run(
                ["ssh", *ssh_opts, target, "/run/current-system/sw/bin/ks-operator-fleet", "request"],
                input=raw_in,
                capture_output=True,
                text=True,
                check=False,
            )
        if res.returncode != 0:
            if res.stderr:
                sys.stderr.write(res.stderr)
                sys.stderr.flush()
            raise RuntimeError(f"operator request failed on {host} (rc={res.returncode})")
        try:
            return json.loads(res.stdout)
        except ValueError as exc:
            raise operator_plan.OperatorPlanError("ks: invalid JSON from fleet operator") from exc

    def _run_dry_run(self) -> int:
        """Execute read-only preflight checks and emit flow timings + diagnostics."""
        cfg = self.cfg
        if self.signed_plan:
            service_host = getattr(self.integration, "service_host", None)
            with self.flow.span("preflight"):
                self._dry_run_hosts, self._deferred_eligible = preflight.run_signed_dry_run_preflight(
                    repo_root=self.repo_root,
                    fleet=self.fleet_name,
                    revision=self.revision or self._git_head(),
                    hosts=self.hosts,
                    modes=self.modes,
                    plans=self.plans,
                    operator_client=self.operator_client,
                    offline=cfg.offline,
                    remote_signature=cfg.remote_signature,
                    local_build=cfg.local_build,
                    service_host=service_host,
                    operator_request=self._operator_request,
                    select_operator_key=lambda: self.select_operator_key(announce=False),
                    probe_signed_cache=lambda h: self._try_signed_os_cache(h, realize=False),
                    tracker=self.flow,
                )
        else:
            self._dry_run_hosts = {
                h: {
                    "mode": self.modes[h],
                    "osNeeded": bool(self.plans[h].os_needed),
                    "osReason": str(self.plans[h].os_reason),
                    "svcComponents": list(self.plans[h].svc_components),
                    "current": self.current_systems.get(h, ""),
                }
                for h in self.hosts
            }

        ok = self.flow.error_count == 0
        if cfg.json_output:
            phases_ms = {
                k: (None if v is None else int(round(v * 1000)))
                for k, v in self._phase_s.items()
            }
            report = self.flow.to_report(
                ok=ok,
                dry_run=True,
                fleet=self.fleet_name,
                revision=self.revision or self._git_head(),
                signed_plan=bool(self.signed_plan),
                deferred_eligible=self._deferred_eligible,
                hosts=self._dry_run_hosts,
                phases_ms=phases_ms,
            )
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
            sys.stdout.flush()
        else:
            summary = flow_metrics.render_flow_summary(self.flow, title="ks: dry-run timing")
            if summary:
                print(summary, file=sys.stderr, flush=True)
        return 0 if ok else 1

    def _run_signed_plan(
        self,
        *,
        on_approval_ready: Callable[[], None] | None = None,
        on_approval_verified: Callable[[], None] | None = None,
    ) -> int:
        _op_request = self._operator_request

        handoff_controller = approval_handoff.HandoffController(
            stderr=sys.stderr,
            on_milestone=self._record_milestone,
        )

        reviewed = False

        def _sign_plan(identity: str, plan_obj: Any) -> dict[str, Any]:
            nonlocal reviewed
            if not reviewed and not self.cfg.verbose and not self.cfg.check_auth:
                from ks_cli import update_tui

                if update_tui.enabled():
                    inventory = self._host_inventory()
                    update_tui.review(plan_obj, {
                        host: inventory.get(host, {}).get("region") or "unassigned"
                        for host in self.hosts
                    })
                reviewed = True
            sign_env = dict(os.environ)
            if not self.cfg.verbose:
                sign_env["KS_QUIET"] = "1"
            try:
                return approval_handoff.sign_plan_with_pty_handoff(
                    [self.operator_client, "sign", identity],
                    json.dumps(plan_obj, separators=(",", ":")),
                    handoff_controller,
                    env=sign_env,
                )
            except RuntimeError as exc:
                raise operator_plan.OperatorPlanError(f"ks: {exc}") from exc

        def _digest_closure(path: str) -> str:
            return subprocess.check_output(
                [self.operator_client, "digest", path], text=True
            ).strip()

        def _copy_closure(host: str, path: str, offline: bool) -> None:
            self._copy_remote_closure(host, path, offline=offline)

        def _on_applied(host: str, target: operator_plan.HostTarget, closure: str | None) -> None:
            self._consumer_hook(
                self.integration.on_signed_applied,
                self.repo_root,
                host,
                target,
                closure,
                plan=self.plans[host],
                state_dir=self.state_dir,
                stderr=sys.stderr,
            )

        targets = {
            h: operator_plan.HostTarget(
                mode=self.modes[h],
                os_needed=self.plans[h].os_needed,
                svc_components=self.plans[h].svc_components,
                svc_tree=self.plans[h].svc_tree,
            )
            for h in self.hosts
        }
        local_services = [h for h in self.hosts if self._has_local_services(h)]
        # A local-only target has no work for the host-side verifier. Normal
        # switch planning has already checked generation drift for this host.
        signed_hosts = [
            h for h, target in targets.items()
            if h not in local_services or target.os_needed or target.svc_components
        ]
        if signed_hosts:
            print("Signed fleet plan. Review the selected changes before approval.", file=sys.stderr)
        service_host = getattr(self.integration, "service_host", None)
        op_timings: dict[str, float] = {}
        ctx = operator_plan.OperatorContext(
            repo_root=self.repo_root,
            fleet=self.fleet_name,
            revision=self.revision,
            local_host=self.local_host,
            hosts=signed_hosts,
            targets=targets,
            dry_run=self.cfg.dry_run,
            offline=self.cfg.offline,
            check_auth=self.cfg.check_auth,
            prepare_only=self.cfg.prepare_only,
            remote_signature=self.cfg.remote_signature,
            remote_signer_supports_deferred=(
                os.environ.get("KS_REMOTE_SIGNER_DEFERRED") == "1"
            ),
            operator_request=_op_request,
            checkout_diagnostic=lambda repo, rev, offline: self._consumer_hook(
                operator_plan.diagnose_clean_head, repo, rev, offline=offline
            ),
            select_operator_key=lambda: self.select_operator_key(announce=False),
            sign_plan=_sign_plan,
            digest_closure=_digest_closure,
            evaluate_closures=self._evaluate_changed_fleet,
            build_changed_fleet=self._build_changed_fleet,
            build_host=self._build_host,
            copy_closure=_copy_closure,
            service_host=service_host,
            package_services=self.integration.package_services if service_host else None,
            on_applied=_on_applied,
            verbose=self.cfg.verbose,
            local_services_eligible=bool(local_services),
            handoff=handoff_controller,
            on_approval_ready=on_approval_ready or self._approval_ready,
            on_approval_verified=on_approval_verified,
            on_milestone=self._record_milestone,
            phase_timings=op_timings,
            on_approval_accepted=self._approval_accepted,
            publish_closures=self._publish_built_closures,
        )
        try:
            with self.flow.span("signed_plan"):
                rc = operator_plan.operator_update(ctx)
            if rc == 0 and not self.cfg.dry_run:
                if local_services:
                    with self.flow.span("local_services"):
                        for host in local_services:
                            self._apply_local_services(host)
            return rc
        except operator_plan.EnrollmentMismatchError as exc:
            self.flow.add_diagnostic(
                "ENROLLMENT_MISMATCH",
                "error",
                str(exc).splitlines()[0],
            )
            print(str(exc), file=sys.stderr, flush=True)
            fallback_hosts = [c.host for c in exc.changes]
            if self._walk_away:
                return 1  # The enrollment error includes exact host-specific recovery commands.
            return self._maybe_sudo_os_fallback(fallback_hosts)
        except operator_plan.HostApplyError as exc:
            self.flow.add_diagnostic(
                f"HOST_{exc.op.upper()}_FAILED",
                "error",
                str(exc),
                host=exc.host,
            )
            print(str(exc), file=sys.stderr, flush=True)
            if exc.op in ("verify", "apply") and not self._walk_away:
                return self._maybe_sudo_os_fallback([exc.host])
            return 1
        except operator_plan.OriginAdvancedError:
            raise
        except operator_plan.OperatorPlanError as exc:
            self.flow.add_diagnostic("OPERATOR_PLAN_ERROR", "error", str(exc))
            print(str(exc), file=sys.stderr, flush=True)
            return 1
        finally:
            total_op_ms = sum(
                int(round(dur_s * 1000))
                for name, dur_s in op_timings.items()
                if name not in ("total", "auth_handoff")
            )
            cursor_ms = max(0, self.flow.elapsed_ms() - total_op_ms)
            for phase_name, dur_s in op_timings.items():
                if phase_name in ("total", "auth_handoff"):
                    continue
                dur_ms = int(round(dur_s * 1000))
                self.flow.record_span(
                    f"op.{phase_name}",
                    start_ms=cursor_ms,
                    duration_ms=dur_ms,
                )
                cursor_ms += dur_ms

    def _maybe_sudo_os_fallback(self, fallback_hosts: Sequence[str]) -> int:
        """Offer an explicit interactive per-host --sudo --os-only recovery without retyping flags."""
        cfg = self.cfg
        if (
            not fallback_hosts
            or cfg.dry_run
            or cfg.check_auth
            or cfg.prepare_only
            or cfg.remote_signature
            or self._walk_away
            or getattr(self, "_in_sudo_fallback", False)
            or not hasattr(sys.stdin, "isatty")
            or not sys.stdin.isatty()
        ):
            return 1
        host_str = " ".join(fallback_hosts)
        print(
            f"ks: fall back to --sudo --os-only for {host_str} now, then resume fleet update? [y/N] ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        try:
            answer = input().strip().lower()
        except EOFError:
            return 1
        if answer not in ("y", "yes"):
            return 1
        fallback_cfg = dataclasses.replace(
            cfg,
            raw_hosts=tuple(fallback_hosts),
            ordinary_ssh=True,
            hardware_key_ssh=False,
            signed_plan=False,
            os_only=True,
            services_only=False,
        )
        fallback_runner = UpdateRunner(
            fallback_cfg,
            integration=self.integration,
        )
        fallback_runner.repo_root = self.repo_root
        fallback_runner.revision = self.revision
        fallback_runner.state_dir = self.state_dir
        fallback_runner.local_host = self.local_host
        fallback_runner.fleet_name = self.fleet_name
        fallback_runner._in_sudo_fallback = True
        rc = fallback_runner._run_update()
        if rc != 0:
            return rc
        # Refresh plans after sudo OS bootstrap and resume remaining fleet work.
        self._in_sudo_fallback = True
        self._compute_plans()
        return self._run_signed_plan()

    @staticmethod
    def _prompt_sudo_retry(host: str) -> bool:
        if not hasattr(sys.stdin, "isatty") or not sys.stdin.isatty():
            return False
        print(
            f"ks: sudo authentication failed on {host}. Retry? [Y/n] ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        try:
            return input().strip().lower() in ("", "y", "yes")
        except EOFError:
            return False

    def _acquire_sudo(self) -> None:
        cfg = self.cfg
        if cfg.mode == "build":
            return
        need_local = False
        self.sudo.prompt_begin()
        try:
            for host in self.hosts:
                if self.modes.get(host, cfg.mode) == "build":
                    continue
                plan = self.plans[host]
                if plan.svc_components or self._has_local_services(host):
                    need_local = True
                if not plan.os_needed:
                    continue
                if host == self.local_host:
                    need_local = True
                    continue
                if host in self._acquired_sudo_hosts:
                    continue
                self._approval_ready()
                target, ssh_opts = self._ssh_setup(host)
                assert self._socket_dir is not None
                rc = 1
                for attempt in range(3):
                    rc = self.sudo.open(
                        host,
                        target,
                        ssh_opts,
                        master=str(self._socket_dir / f"{host}.sock"),
                    )
                    if rc != 1 or attempt >= 2 or not self._prompt_sudo_retry(host):
                        break
                if rc != 0:
                    raise RuntimeError(
                        f"ks: sudo authentication failed on {host}; nothing was changed"
                    )
                self._acquired_sudo_hosts.add(host)
        finally:
            self.sudo.prompt_end()

        if need_local and not self._acquired_local_sudo:
            self._approval_ready()
            rc = 1
            for attempt in range(3):
                rc = self.sudo.hold_local()
                if rc != 1 or attempt >= 2 or not self._prompt_sudo_retry(self.local_host):
                    break
            if rc != 0:
                raise RuntimeError(
                    f"ks: sudo authentication failed on {self.local_host}; nothing was changed"
                )
            self._acquired_local_sudo = True
        if self._phase_s["approvalReadyMs"] is not None:
            self._approval_accepted()

    def _activate_local(self, closure: str, mode: str) -> None:
        self.sudo.require_local(self.local_host)
        sudo_cmd = ["sudo", "-n"]
        if os.environ.get("SSH_AUTH_SOCK"):
            sudo_cmd.append("--preserve-env=SSH_AUTH_SOCK")
        print(f"{self.local_host}: activating OS ({mode})...", file=sys.stderr, flush=True)
        subprocess.run([*sudo_cmd, f"{closure}/sw/bin/ks-dotfiles-preflight"], check=True)
        guard = Path(closure) / "sw/bin/ks-dotfiles-test-guard"
        has_guard = guard.is_file() or not Path(closure).exists()
        if has_guard:
            guard_action = "arm" if mode == "test" else "disarm"
            subprocess.run([*sudo_cmd, str(guard), guard_action], check=True)

        rebuild_bin = shutil.which("nixos-rebuild") or "nixos-rebuild"
        systemd_run = shutil.which("systemd-run")
        if systemd_run:
            journalctl = shutil.which("journalctl")
            if self.cfg.verbose and sys.stderr.isatty() and journalctl:
                self._journal_proc = subprocess.Popen(
                    [
                        journalctl,
                        "-u",
                        "ks-dev-activation.service",
                        "-n",
                        "0",
                        "-f",
                        "--no-pager",
                        "-o",
                        "cat",
                    ],
                    stdout=sys.stderr,
                    stderr=subprocess.DEVNULL,
                )
            elif self.cfg.verbose:
                print(
                    "Activation log: journalctl -u ks-dev-activation.service -f",
                    file=sys.stderr,
                    flush=True,
                )

            subprocess.run(
                [*sudo_cmd, "systemctl", "reset-failed", "ks-dev-activation.service"],
                stderr=subprocess.DEVNULL,
                check=False,
            )
            res = subprocess.run(
                [
                    *sudo_cmd,
                    "systemd-run",
                    "--unit=ks-dev-activation",
                    "--collect",
                    "--wait",
                    "--service-type=exec",
                    "--property=StandardOutput=journal",
                    "--property=StandardError=journal",
                    f"--setenv=PATH={closure}/sw/bin:/run/current-system/sw/bin",
                    rebuild_bin,
                    mode,
                    "--no-reexec",
                    "--store-path",
                    closure,
                ],
                stdout=None if self.cfg.verbose else subprocess.DEVNULL,
                stderr=None if self.cfg.verbose else subprocess.PIPE,
                text=True,
                check=False,
            )
            self._stop_journal_follower()
            if res.returncode != 0:
                if not self.cfg.verbose and res.stderr:
                    sys.stderr.write(res.stderr)
                    sys.stderr.flush()
                if journalctl:
                    subprocess.run(
                        [
                            journalctl,
                            "-u",
                            "ks-dev-activation.service",
                            "-n",
                            "80",
                            "--no-pager",
                            "-o",
                            "cat",
                        ],
                        stdout=sys.stderr,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
        else:
            res = subprocess.run(
                [*sudo_cmd, rebuild_bin, mode, "--no-reexec", "--store-path", closure],
                check=False,
            )

        if res.returncode != 0:
            if mode == "test" and has_guard:
                subprocess.run([*sudo_cmd, str(guard), "restore"], check=False)
            sys.exit(res.returncode)

    def _copy_remote_closure(
        self, host: str, path: str, *, offline: bool
    ) -> tuple[str, list[str]]:
        target, ssh_opts = self._ssh_setup(host)
        inherited = "" if self.hardware_key_ssh or self.signed_plan else os.environ.get("NIX_SSHOPTS", "")
        env = {**os.environ, "NIX_SSHOPTS": f"{shlex.join(ssh_opts)} {inherited}".strip()}
        if not offline and self._signed_os_closures.get(host) == path:
            sig_opts = ["--option", "require-sigs", "true"]
        else:
            # Locally built closures may be unsigned. The signed-plan path is
            # authenticated by the plan and verified against its closure digest.
            sig_opts = ["--no-check-sigs"]
        copy_opts = (
            ["--offline", "--option", "substitute", "false"]
            if offline else ["--substitute-on-destination", *self._nix_args]
        )
        self._run_nix_checked(
            ["nix", "copy", *copy_opts, *sig_opts, "--to", f"ssh-ng://{target}", path],
            env=env,
        )
        self._pin_remote_gcroot(host, target, ssh_opts, path)
        return target, ssh_opts

    def _activate_remote(self, host: str, closure: str, mode: str) -> None:
        stream_logs = "1" if (self.cfg.verbose and sys.stderr.isatty()) else "0"
        if not self.sudo.has(host):
            raise RuntimeError(f"ks: lost the held sudo session on {host}")
        print(f"{host}: copying closure...", file=sys.stderr, flush=True)
        target, ssh_opts = self._copy_remote_closure(host, closure, offline=self.cfg.offline)
        self._consumer_hook(
            self.integration.pre_remote_activate, self.repo_root, host, target, ssh_opts
        )

        print(f"{host}: activating OS ({mode})...", file=sys.stderr, flush=True)
        rc, out = self.sudo.run(
            host, f"exec 1>&2\n{REMOTE_ACTIVATE_SCRIPT}", closure, mode, stream_logs
        )
        if out:
            sys.stderr.write(out)
            sys.stderr.flush()
        if rc != 0:
            sys.exit(rc)

    def _recovery_command(self) -> str:
        cfg = self.cfg
        args = ["ks", "update", "--flake", str(self.repo_root)]
        args.append("--signed-plan" if self.signed_plan else "--sudo")
        for enabled, flag in (
            (cfg.offline, "--offline"),
            (cfg.os_only, "--os-only"),
            (cfg.services_only, "--services-only"),
            (cfg.no_publish_cache, "--no-publish-cache"),
            (cfg.force, "--force"),
            (cfg.local_build, "--local-build"),
            (cfg.dev_mode, "--dev"),
        ):
            if enabled:
                args.append(flag)
        if cfg.relock:
            args.append("--lock")
        if cfg.mode != "switch" or cfg.explicit_switch:
            args.append(f"--{cfg.mode}")
        if cfg.store_path:
            args.extend(["--store-path", cfg.store_path])
        args.extend(self.hosts)
        if cfg.extra_args:
            args.extend(("--", *cfg.extra_args))
        return shlex.join(args)

    def run(self) -> int:
        self._run_started = time.monotonic()
        cfg = self.cfg
        if cfg.offline:
            print(
                "OFFLINE recovery: remote main freshness unknown. Verify the local revision before signing.",
                file=sys.stderr,
                flush=True,
            )

        self._sync_repo()
        if (
            not cfg.relock
            or cfg.dry_run or cfg.offline or cfg.store_path
            or (self.repo_root / "lib/ks_update/integration.py").is_file()
        ):
            return self._run_update()
        if cfg.check_auth or cfg.prepare_only:
            raise RuntimeError("ks: --lock requires an update run")
        if cfg.signed_plan or self._load_fleet_trust().get("operatorApproval") is True:
            raise RuntimeError("ks: relock enrolled fleets through a reviewed flake.lock change")

        git = ["git", "-C", str(self.repo_root)]
        lock = self.repo_root / "flake.lock"
        original = lock.read_bytes() if lock.exists() else None
        self._relock_pending = True
        try:
            result = self._run_update()
        except BaseException:
            self._restore_lock(lock, original)
            raise
        finally:
            self._relock_pending = False
        if result:
            self._restore_lock(lock, original)
        elif lock.read_bytes() != original:
            push_env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND") or "ssh -o BatchMode=yes",
            }
            subprocess.run([*git, "add", "--", "flake.lock"], stdin=subprocess.DEVNULL, check=True)
            subprocess.run(
                [*git, "commit", "-m", "chore(flake): relock inputs", "--", "flake.lock"],
                stdin=subprocess.DEVNULL,
                check=True,
            )
            subprocess.run([*git, "push"], stdin=subprocess.DEVNULL, env=push_env, check=True)
        return result

    @staticmethod
    def _restore_lock(lock: Path, original: bytes | None) -> None:
        if original is None:
            lock.unlink(missing_ok=True)
        elif not lock.is_file() or lock.read_bytes() != original:
            lock.write_bytes(original)

    def _record_timing_receipt(self, *, started: float, exit_code: int) -> None:
        try:
            cfg = self.cfg
            if cfg.dry_run or cfg.check_auth or cfg.preview:
                return
            target = _timings_path(self.state_dir)
            if target is None:
                return
            rev = self.revision or self._git_head()
            record = {
                "schemaVersion": 1,
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "rev": rev,
                "hosts": list(self.hosts),
                "mode": "prepare" if cfg.prepare_only else cfg.mode,
                "signedPlan": bool(self.signed_plan),
                "exitCode": exit_code,
                "cacheHits": sorted(self._signed_os_closures),
                "cacheMisses": sorted(self._cache_misses),
                "phasesMs": {
                    **{
                        k: int(round(v * 1000))
                        for k, v in self._phase_s.items()
                        if v is not None
                    },
                    "totalMs": int(round(max(0.0, time.monotonic() - started) * 1000)),
                },
                "spans": [s.to_dict() for s in self.flow.spans],
                "diagnostics": [d.to_dict() for d in self.flow.diagnostics],
            }
            _append_timing_receipt(record, path=target)
        except Exception:
            pass

    def _run_update(self) -> int:
        self.flow = flow_metrics.FlowTracker()
        exit_code = 1
        replanning = False
        try:
            exit_code = self._run_update_inner()
            return exit_code
        except operator_plan.OriginAdvancedError:
            replanning = True
            raise
        except subprocess.CalledProcessError as exc:
            exit_code = exc.returncode or 1
            raise
        except SystemExit as exc:
            exit_code = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
            raise
        finally:
            self._record_timing_receipt(started=self._run_started, exit_code=exit_code)
            if exit_code and self._walk_away and not replanning and exit_code not in (130, 143):
                warn(f"inspect completed hosts, then resume with `{self._recovery_command()}`")

    def _run_update_inner(self) -> int:
        cfg = self.cfg
        # Load consumer integration AFTER repo sync so a fast-forwarded checkout
        # takes effect immediately in-process without needing to re-exec.
        if self._explicit_integration is None:
            self.integration = load_integration(self.repo_root)
        nix_cache_args = tuple(getattr(self.integration, "nix_cache_args", ()) or ())
        self._nix_args = list(NIX_OFFLINE_ARGS if cfg.offline else nix_cache_args)

        with self.flow.span("resolve"):
            self._resolve_targets_and_modes()
        if cfg.headless_fallback_notice and not self.signed_plan:
            print(
                "ks: remote SSH/headless terminal detected (no local USB security key); using --sudo.",
                file=sys.stderr,
                flush=True,
            )
            if (
                self._enrolled
                and not cfg.dry_run
                and not cfg.preview
                and not cfg.check_auth
                and cfg.mode != "build"
            ):
                if not hasattr(sys.stdin, "isatty") or not sys.stdin.isatty():
                    raise RuntimeError(
                        "ks: unsigned activation on an enrolled fleet requires interactive confirmation or explicit --sudo."
                    )
                print(
                    "ks: enrolled fleet detected; continue with --sudo without hardware-key approval? [y/N] ",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    answer = input().strip().lower()
                except EOFError:
                    answer = ""
                if answer not in ("y", "yes"):
                    print("ks: cancelled.", file=sys.stderr, flush=True)
                    return 1
        with self._time_phase("planMs"), self.flow.span("plan"):
            self._compute_plans()

        if cfg.preview:
            return self._run_preview()

        if cfg.dry_run:
            return self._run_dry_run()

        if not self.signed_plan and cfg.mode != "build":
            self._acquire_sudo()
        if self._relock_pending:
            prev_sudo_hosts = {
                h
                for h in self.hosts
                if self.modes.get(h, cfg.mode) != "build"
                and (
                    self.plans[h].os_needed
                    or self.plans[h].svc_components
                    or self._has_local_services(h)
                )
            }
            subprocess.run(
                ["nix", "flake", "update", "--flake", str(self.repo_root)],
                stdin=subprocess.DEVNULL,
                check=True,
            )
            with self._time_phase("planMs"), self.flow.span("plan"):
                self._compute_plans()
            next_sudo_hosts = {
                h
                for h in self.hosts
                if self.modes.get(h, cfg.mode) != "build"
                and (
                    self.plans[h].os_needed
                    or self.plans[h].svc_components
                    or self._has_local_services(h)
                )
            }
            if (
                not self.signed_plan
                and cfg.mode != "build"
                and (next_sudo_hosts - prev_sudo_hosts)
            ):
                self._acquire_sudo()
        with self.flow.span("ci_wait"):
            self._wait_for_ci_if_needed()

        before_heartbeats: dict[str, heartbeat.HostHeartbeat] | None = None
        if self.signed_plan:
            # Capture pre-activation heartbeats strictly AFTER YubiKey approval &
            # verification (off the pre-auth critical path, with zero background
            # thread fork hazard during PTY signing) and strictly BEFORE `apply`.
            def _capture_before_heartbeats() -> None:
                nonlocal before_heartbeats
                if before_heartbeats is None and self._should_capture_heartbeat():
                    try:
                        with self.flow.span("heartbeat_before"):
                            before_heartbeats = self._capture_fleet_heartbeats()
                    except Exception:
                        before_heartbeats = None

            with (nullcontext() if cfg.prepare_only else self._time_phase("activateMs")):
                rc = self._run_signed_plan(
                    on_approval_verified=_capture_before_heartbeats,
                )
            if rc == 0 and before_heartbeats is not None:
                with self.flow.span("heartbeat_after"):
                    after_heartbeats = self._capture_fleet_heartbeats()
                table = heartbeat.render_heartbeat_delta(
                    before_heartbeats, after_heartbeats, host_order=self.hosts
                )
                if table:
                    sys.stdout.write(table)
                    sys.stdout.flush()
            return rc

        if not cfg.dry_run:
            if cfg.check_auth:
                for host in self.hosts:
                    if host != self.local_host:
                        rc, out = self.sudo.run(host, "id -u")
                        if rc != 0 or out.strip() != "0":
                            return 1
                    print(f"{host}: sudo verified", flush=True)
                return 0
            if self._should_capture_heartbeat():
                before_heartbeats = self._capture_fleet_heartbeats()
            if self.fleet and not cfg.extra_args:
                self._build_changed_fleet()
                self._publish_built_closures()

        switched_local = False
        ran_local = False
        for host in self.hosts:
            if cfg.dry_run:
                continue
            if host == self.local_host:
                ran_local = True
            plan = self.plans[host]
            mode = self.modes[host]
            current_sys = self.current_systems[host]
            if not plan.os_needed and not plan.svc_components and not self._has_local_services(host):
                print(f"{host}: up to date", flush=True)
                continue

            # Layer 1: OS
            if plan.os_needed:
                if cfg.store_path:
                    closure = cfg.store_path
                elif host in self.closures:
                    closure = self.closures[host]
                else:
                    closure = self._build_host(host)
                    self._publish_built_closures()
                if mode == "build":
                    print(closure, flush=True)
                    continue
                staged_sys = "unknown"
                if mode == "boot" and not cfg.store_path and not cfg.force:
                    staged_sys = self._read_staged_system(host)
                with self._time_phase("activateMs"):
                    if mode == "switch" and closure == current_sys:
                        print(f"{host}: {closure} is already active", flush=True)
                    elif (
                        mode == "boot"
                        and not cfg.store_path
                        and not cfg.force
                        and closure
                        and closure == staged_sys
                    ):
                        print(f"{host}: {closure} is already staged", flush=True)
                    elif host == self.local_host:
                        self._activate_local(closure, mode)
                        switched_local = True
                    else:
                        self._activate_remote(host, closure, mode)
                print(f"{host}: os {mode} done ({closure})", flush=True)

                if cfg.store_path:
                    self.integration.forget_os(host, state_dir=self.state_dir)
                elif mode in ("switch", "boot"):
                    self.integration.record_os(
                        self.repo_root,
                        host,
                        fingerprint=plan.os_fingerprint,
                        mode=mode,
                        closure=closure,
                        state_dir=self.state_dir,
                    )

            # Layer 2: Consumer service components
            for comp in plan.svc_components:
                self.sudo.require_local(self.local_host)
                self._consumer_hook(
                    self.integration.apply_service_component,
                    self.repo_root,
                    host,
                    comp,
                    fingerprint=plan.svc_fingerprints.get(comp, ""),
                    force=cfg.force,
                    state_dir=self.state_dir,
                )

            self._apply_local_services(host)

        self._consumer_hook(
            self.integration.post_update,
            self.repo_root,
            local_host=self.local_host,
            local_mode=self.modes.get(self.local_host, cfg.mode),
            switched_local=switched_local,
            ran_local=ran_local,
            dry_run=cfg.dry_run,
            force=cfg.force,
            os_only=cfg.os_only,
        )
        if before_heartbeats is not None:
            after_heartbeats = self._capture_fleet_heartbeats()
            table = heartbeat.render_heartbeat_delta(
                before_heartbeats, after_heartbeats, host_order=self.hosts
            )
            if table:
                sys.stdout.write(table)
                sys.stdout.flush()
        return 0


def cmd_update(
    args: Sequence[str],
    explicit_flake: str | None,
    local_host: str,
    *,
    geteuid: Callable[[], int] = os.geteuid,
) -> int:
    """Entrypoint for `ks update`."""

    def _on_sigint(_signum: int, _frame: Any) -> None:
        raise SystemExit(130)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    prev_int = signal.signal(signal.SIGINT, _on_sigint)
    prev_term = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        try:
            cfg = parse_args(args, explicit_flake=explicit_flake, geteuid=geteuid)
        except CliHelpRequested:
            sys.stdout.write(USAGE)
            return 0
        except CliUsageError as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return exc.exit_code

        for attempt in range(2):
            try:
                runner = UpdateRunner(cfg, local_host=local_host)
            except CliUsageError as exc:
                print(str(exc), file=sys.stderr, flush=True)
                return exc.exit_code

            try:
                return runner.run()
            except operator_plan.OriginAdvancedError as exc:
                if attempt or cfg.dev_mode or cfg.offline:
                    print(str(exc), file=sys.stderr, flush=True)
                    return 1
                print(
                    "ks: main advanced. Pulling and preparing a fresh plan for review.",
                    file=sys.stderr,
                    flush=True,
                )
            except KeyboardInterrupt:
                return 130
            except subprocess.CalledProcessError as exc:
                return exc.returncode or 1
            except RuntimeError as exc:
                print(str(exc), file=sys.stderr, flush=True)
                return 1
            finally:
                runner.cleanup()
        return 1
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
