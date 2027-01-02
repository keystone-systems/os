"""Host-agnostic signed operator fleet 2PC planner for `ks update`.

Stdlib-only Python (zero jq dependency). Enforces all host-side security
invariants:
- Non-blocking checkout lock (flock) so concurrent sessions cannot collide.
- Clean main HEAD check before status, prepare, sign, verify, and apply.
- Fail-closed enrollment verification across every changed OS host before
  activation, with migration guidance (`ks update --sudo --os-only <hosts>`).
- Deferred plans authorize expected store paths before realization. The builder
  attests the realized closures after confirming they match the approved paths.
"""

from __future__ import annotations

import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from ks_cli import approval_handoff

PROTOCOL_OS = "keystone-operator-os-v1"
PROTOCOL_UPDATE = "keystone-operator-update-v2"
PROTOCOL_CHECK = "keystone-operator-check-v1"
ATTEST_NAMESPACE = "keystone-operator-attest-v1"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
IDENTITY_PATH_RE = re.compile(r"^[a-zA-Z0-9_./-]+$")
PLAN_TTL_SECONDS = 600
DEFERRED_PLAN_TTL_SECONDS = 7200
MAX_SIGNATURE_BYTES = 8192
REMOTE_SIG_TIMEOUT_SECONDS = 600
MAX_SIGN_ATTEMPTS = 3
MAX_PARALLEL_HOSTS = 8


class OperatorPlanError(RuntimeError):
    """Fail-closed error raised during signed operator fleet orchestration."""


class OriginAdvancedError(OperatorPlanError):
    """A clean checkout fell behind origin/main before activation."""


class HostApplyError(OperatorPlanError):
    """Raised when a specific host rejects or fails a 2PC operation."""

    def __init__(self, host: str, op: str, message: str) -> None:
        self.host = host
        self.op = op
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class EnrollmentChange:
    host: str
    installed_enrollment: str | None
    candidate_enrollment: str | None
    installed_service_handler: str | None = None
    candidate_service_handler: str | None = None
    reason: str = "enrollment hash changed"


class EnrollmentMismatchError(OperatorPlanError):
    """Raised when one or more hosts have missing or changed fleet enrollment."""

    def __init__(self, changes: Sequence[EnrollmentChange]) -> None:
        self.changes = tuple(changes)
        super().__init__(format_enrollment_migration_guidance(self.changes))


def format_enrollment_migration_guidance(changes: Sequence[EnrollmentChange]) -> str:
    """Format clear, actionable in-place migration guidance for enrollment changes."""
    hosts = [c.host for c in changes]
    host_list = ", ".join(hosts)
    sudo_cmd = "ks update --sudo --os-only " + " ".join(hosts)
    lines = [f"ks: fleet enrollment changed on: {host_list}"]
    for change in changes:
        detail = change.reason
        if (
            change.installed_service_handler
            and change.candidate_service_handler
            and change.installed_service_handler != change.candidate_service_handler
        ):
            detail = (
                f"serviceHandler changed "
                f"({change.installed_service_handler} -> {change.candidate_service_handler})"
            )
        elif change.candidate_service_handler and change.installed_enrollment and change.candidate_enrollment:
            detail = (
                f"enrollment hash changed "
                f"(candidate serviceHandler: {change.candidate_service_handler})"
            )
        lines.append(f"  - {change.host}: {detail}")
        lines.append(
            f"    installed enrollment: {change.installed_enrollment or '<missing/invalid>'}"
        )
        lines.append(
            f"    candidate enrollment: {change.candidate_enrollment or '<missing/invalid>'}"
        )
    lines.extend(
        [
            "Signed operator plans cannot change fleet enrollment (fail-closed security invariant).",
            "To migrate in place with explicit operator sudo, run:",
            f"  {sudo_cmd}",
            "Then re-run:",
            "  ks update",
        ]
    )
    return "\n".join(lines)


def diagnose_clean_head(repo_root: Path, revision: str, *, offline: bool) -> str | None:
    """Return None if repo_root is a clean main checkout matching revision and origin/main, else a reason."""

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND") or "ssh -o BatchMode=yes",
        }
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    branch = _git("branch", "--show-current")
    if branch.returncode != 0 or branch.stdout.strip() != "main":
        actual = branch.stdout.strip() if branch.returncode == 0 else "<unknown>"
        return f"not on branch main (currently '{actual}')"
    head = _git("rev-parse", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != revision:
        actual = head.stdout.strip()[:12] if head.returncode == 0 else "<unknown>"
        return f"HEAD ({actual}) does not match expected revision ({revision[:12]})"
    origin_main = _git("rev-parse", "origin/main")
    if offline and (origin_main.returncode != 0 or origin_main.stdout.strip() != revision):
        actual = origin_main.stdout.strip()[:12] if origin_main.returncode == 0 else "<unknown>"
        return f"origin/main ({actual}) does not match expected revision ({revision[:12]})"
    dirty = _git("status", "--porcelain")
    if dirty.returncode != 0 or dirty.stdout.strip() != "":
        return "working tree has uncommitted changes"
    if offline:
        return None
    ls_remote = _git("ls-remote", "--exit-code", "origin", "refs/heads/main")
    if ls_remote.returncode != 0:
        return "failed to query origin/main"
    remote_line = ls_remote.stdout.strip()
    if remote_line != f"{revision}\trefs/heads/main":
        remote_rev = remote_line.split()[0] if remote_line else ""
        if not remote_rev:
            return "failed to query origin/main"
        # Verify signed revision is strictly an ancestor of the remote tip (fast-forward advance),
        # never a rollback or divergent force-push. Use --refmap= so only FETCH_HEAD is updated
        # and refs/remotes/origin/main is never mutated.
        fetched = _git("fetch", "--quiet", "--no-tags", "--refmap=", "origin", "refs/heads/main")
        fetch_head = _git("rev-parse", "FETCH_HEAD") if fetched.returncode == 0 else None
        if (
            fetched.returncode == 0
            and fetch_head is not None
            and fetch_head.returncode == 0
            and fetch_head.stdout.strip() == remote_rev
        ):
            anc = _git("merge-base", "--is-ancestor", revision, remote_rev)
            if anc.returncode == 0:
                return f"origin/main advanced to {remote_rev[:12]} (signed revision {revision[:12]})"
        return (
            f"origin/main diverged or rolled back to {remote_rev[:12]} "
            f"(signed revision {revision[:12]} is not an ancestor)"
        )
    return None


def check_clean_head(repo_root: Path, revision: str, *, offline: bool) -> bool:
    """Verify repo_root is a clean main checkout matching revision and origin/main."""
    return diagnose_clean_head(repo_root, revision, offline=offline) is None


def select_connected_operator_key() -> str:
    """Resolve the single connected Keystone FIDO2 SSH key handle via `ssh -G`."""
    res = subprocess.run(
        ["ssh", "-G", "root@localhost"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise OperatorPlanError("ks: ssh -G root@localhost failed")
    home_prefix = os.path.expanduser("~") + "/.ssh/id_ed25519_sk_"
    found = ""
    for line in res.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        field, path = parts[0].strip(), parts[1].strip()
        if field != "identityfile" or not path.startswith(home_prefix):
            continue
        if not IDENTITY_PATH_RE.fullmatch(path):
            continue
        if not (os.access(path, os.R_OK) and os.access(f"{path}.pub", os.R_OK)):
            continue
        if found and found != path:
            raise OperatorPlanError(
                "ks: multiple registered keys connected. Leave only the intended one plugged in."
            )
        found = path
    if not found:
        raise OperatorPlanError(
            "ks: no connected Keystone SSH security key found for the fleet. "
            "Connect a registered key or explicitly use --sudo."
        )
    return found


def validate_host_status(
    host: str, mode: str, fleet: str, status: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate a host's `status` response (fail closed)."""
    if (
        not isinstance(status, Mapping)
        or status.get("protocol") != PROTOCOL_OS
        or status.get("fleet") != fleet
        or status.get("name") != host
        or status.get("mode") != mode
        or (mode != "boot" and status.get("current") != status.get("staged"))
    ):
        raise OperatorPlanError(f"ks: {host} returned invalid fleet status")
    return dict(status)


def validate_candidate_policy(
    host: str,
    revision: str,
    before: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    installed_policy: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, EnrollmentChange | None]:
    """Verify candidate operator-fleet.json against installed status."""
    if (
        not isinstance(candidate, Mapping)
        or candidate.get("revision") != revision
        or candidate.get("fleet") != before.get("fleet")
        or candidate.get("name") != before.get("name")
        or candidate.get("mode") != before.get("mode")
    ):
        raise OperatorPlanError(
            f"ks: {host} candidate operator-fleet.json does not match revision/fleet/host/mode"
        )

    before_enroll = before.get("enrollment")
    cand_enroll = candidate.get("enrollment")
    before_valid = isinstance(before_enroll, str) and bool(HEX64_RE.fullmatch(before_enroll))
    cand_valid = isinstance(cand_enroll, str) and bool(HEX64_RE.fullmatch(cand_enroll))
    if not before_valid or not cand_valid or cand_enroll != before_enroll:
        installed_handler = (
            installed_policy.get("serviceHandler")
            if isinstance(installed_policy, Mapping)
            and isinstance(installed_policy.get("serviceHandler"), str)
            else None
        )
        cand_handler = (
            candidate.get("serviceHandler")
            if isinstance(candidate.get("serviceHandler"), str)
            else None
        )
        if not before_valid:
            reason = "installed host is missing a valid fleet enrollment hash"
        elif not cand_valid:
            reason = "candidate closure is missing a valid fleet enrollment hash"
        else:
            reason = "fleet enrollment hash changed"
        return None, EnrollmentChange(
            host=host,
            installed_enrollment=before_enroll if isinstance(before_enroll, str) else None,
            candidate_enrollment=cand_enroll if isinstance(cand_enroll, str) else None,
            installed_service_handler=installed_handler,
            candidate_service_handler=cand_handler,
            reason=reason,
        )

    new_ds = candidate.get("datasets")
    old_ds = before.get("datasets")
    if not isinstance(new_ds, Mapping) or not isinstance(old_ds, Mapping):
        raise OperatorPlanError(f"ks: {host} missing datasets map in operator policy")

    changes = [
        {"dataset": key, "before": old_ds.get(key), "after": new_ds.get(key)}
        for key in sorted(set(new_ds.keys()) | set(old_ds.keys()))
        if new_ds.get(key) != old_ds.get(key)
    ]
    return (
        {
            "rollback": before.get("current"),
            "staged": before.get("staged"),
            "changes": changes,
        },
        None,
    )


def _read_remote_signature(fd: int, timeout_s: int = REMOTE_SIG_TIMEOUT_SECONDS) -> str:
    """Read a single JSON-encoded SSH signature line from fd (max 8192 bytes)."""
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OperatorPlanError("ks: timed out waiting for remote signature")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise OperatorPlanError("ks: timed out waiting for remote signature")
        chunk = os.read(fd, 1)
        if not chunk or chunk == b"\n":
            break
        buf.extend(chunk)
        if len(buf) > MAX_SIGNATURE_BYTES:
            raise OperatorPlanError("ks: remote signature exceeds 8192 byte limit")
    raw = buf.decode("utf-8", errors="strict").strip()
    if not raw:
        raise OperatorPlanError("ks: empty remote signature")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise OperatorPlanError("ks: invalid JSON remote signature") from exc
    if not isinstance(parsed, str) or not parsed.startswith("-----BEGIN SSH SIGNATURE-----"):
        raise OperatorPlanError("ks: remote signature must be an SSH signature string")
    return parsed


def generate_attestor_keypair() -> tuple[Path, Path, str]:
    """Generate an ephemeral Ed25519 attestor keypair in a 0700 temp directory."""
    tmpdir = Path(tempfile.mkdtemp(prefix="ks-operator-attest-"))
    os.chmod(tmpdir, 0o700)
    key_path = tmpdir / "id_ed25519"
    res = subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise OperatorPlanError(f"ks: failed to generate attestor key: {res.stderr.strip()}")
    pub_parts = (tmpdir / "id_ed25519.pub").read_text(encoding="utf-8").strip().split()
    if len(pub_parts) < 2 or pub_parts[0] != "ssh-ed25519":
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise OperatorPlanError("ks: generated attestor public key is invalid")
    return tmpdir, key_path, f"{pub_parts[0]} {pub_parts[1]}"


def sign_build_attestation(
    key_path: Path, plan_hash: str, host: str, closure: str, digest: str
) -> str:
    """Sign a deferred build attestation binding (plan_hash, host, closure, digest)."""
    payload = f"{plan_hash}\n{host}\n{closure}\n{digest}\n"
    env = dict(os.environ)
    env["SSH_AUTH_SOCK"] = ""
    env["SSH_ASKPASS_REQUIRE"] = "never"
    res = subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key_path), "-n", ATTEST_NAMESPACE],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.startswith("-----BEGIN SSH SIGNATURE-----"):
        raise OperatorPlanError(
            f"ks: failed to sign build attestation for {host}: {res.stderr.strip()}"
        )
    return res.stdout


@dataclass
class HostTarget:
    mode: str
    os_needed: bool = True
    svc_components: tuple[str, ...] = ()
    svc_tree: str | None = None


@dataclass
class OperatorContext:
    repo_root: Path
    fleet: str
    revision: str
    local_host: str
    hosts: Sequence[str]
    targets: Mapping[str, HostTarget]
    dry_run: bool = False
    offline: bool = False
    check_auth: bool = False
    prepare_only: bool = False
    remote_signature: bool = False
    operator_request: Callable[[str, Mapping[str, Any]], dict[str, Any]] = None  # type: ignore[assignment]
    select_operator_key: Callable[[], str] = select_connected_operator_key
    sign_plan: Callable[[str, Mapping[str, Any]], dict[str, Any]] = None  # type: ignore[assignment]
    digest_closure: Callable[[str], str] = None  # type: ignore[assignment]
    build_host: Callable[[str], str] = None  # type: ignore[assignment]
    copy_closure: Callable[[str, str, bool], None] = None  # type: ignore[assignment]
    clean_head: Callable[[Path, str, bool], bool] | None = None
    checkout_diagnostic: Callable[[Path, str, bool], str | None] | None = None
    read_installed_policy: Callable[[str], Mapping[str, Any] | None] | None = None
    service_host: str | None = None
    package_services: Callable[[Path, str], list[Any]] | None = None
    build_changed_fleet: Callable[[Sequence[str]], dict[str, str]] | None = None
    on_applied: Callable[[str, HostTarget, str | None], None] | None = None
    now_fn: Callable[[], int] = lambda: int(time.time())
    stdout: TextIO = sys.stdout
    stderr: TextIO = sys.stderr
    remote_plan_fd: int = 3
    remote_sig_fd: int = 4
    generate_attestor: Callable[[], tuple[Path | None, Path, str]] | None = None
    sign_attestation: Callable[[Path, str, str, str, str], str] | None = None
    evaluate_closures: Callable[[Sequence[str]], Mapping[str, str]] | None = None
    local_signer_supports_deferred: Callable[[], bool] | None = None
    remote_signer_supports_deferred: bool = False
    verbose: bool = False
    local_services_eligible: bool = False
    confirm_retry: Callable[[str], bool] | None = None
    phase_timings: dict[str, float] | None = None
    initial_statuses: Mapping[str, Mapping[str, Any]] | None = None
    handoff: approval_handoff.HandoffController | None = None
    on_approval_ready: Callable[[], None] | None = None
    on_approval_verified: Callable[[], None] | None = None
    on_milestone: Callable[[str], None] | None = None
    on_approval_accepted: Callable[[], None] | None = None
    publish_closures: Callable[[], None] | None = None


def _default_confirm_retry(prompt: str, stderr: TextIO) -> bool:
    """Prompt an interactive operator to retry a failed hardware/auth step."""
    if not hasattr(sys.stdin, "isatty") or not sys.stdin.isatty():
        return False
    print(f"{prompt} [Y/n] ", end="", file=stderr, flush=True)
    try:
        return input().strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def run_parallel(
    items: Sequence[str],
    fn: Callable[[str], Any],
) -> dict[str, Any]:
    """Run fn(item) concurrently when >1 items, preserving deterministic order."""
    if not items:
        return {}
    if len(items) == 1:
        return {items[0]: fn(items[0])}
    workers = min(len(items), MAX_PARALLEL_HOSTS)
    results: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {item: pool.submit(fn, item) for item in items}
        for item in items:
            results[item] = futs[item].result()
    return results


_run_parallel = run_parallel


def _format_timings(timings: Mapping[str, float], total: float) -> str:
    parts = [f"{k} {v:.1f}s" for k, v in timings.items() if v >= 0.05]
    parts.append(f"total {total:.1f}s")
    return "ks: timing — " + " · ".join(parts)


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _supports_deferred(status: Mapping[str, Any]) -> bool:
    return status.get("deferred") is True


def _cancel_hosts(ctx: OperatorContext, hosts: Sequence[str]) -> None:
    for h in hosts:
        try:
            ctx.operator_request(h, {"op": "cancel"})
        except Exception:
            pass


def _build_and_verify_closures(
    ctx: OperatorContext,
    changed: Sequence[str],
    service_target: str | None,
    states: Mapping[str, dict[str, Any]],
    closures: dict[str, str | None],
    digests: dict[str, str | None],
    *,
    expected_closures: Mapping[str, str] | None = None,
) -> None:
    os_hosts = [h for h in changed if ctx.targets[h].os_needed]
    if os_hosts and not ctx.offline and ctx.build_changed_fleet is not None:
        built = ctx.build_changed_fleet(os_hosts)
        closures.update(built)

    enrollment_changes: list[EnrollmentChange] = []
    for h in changed:
        plan_view = ctx.targets[h]
        if not plan_view.os_needed:
            if h != service_target:
                raise OperatorPlanError(f"ks: {h} marked changed without OS or service work")
            closures[h] = None
            digests[h] = None
            continue

        path = closures.get(h)
        if not path:
            path = ctx.build_host(h)
            closures[h] = path

        if expected_closures is not None and path != expected_closures[h]:
            raise OperatorPlanError(
                f"ks: {h} built closure {path} does not match approved closure {expected_closures[h]}"
            )

        policy_file = Path(path) / "etc/keystone/operator-fleet.json"
        try:
            candidate = json.loads(policy_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OperatorPlanError(
                f"ks: {h} built closure missing readable operator-fleet.json: {policy_file}"
            ) from exc

        installed_policy: Mapping[str, Any] | None = None
        if ctx.read_installed_policy is not None:
            installed_policy = ctx.read_installed_policy(h)
        elif h == ctx.local_host:
            local_policy_path = Path("/etc/keystone/operator-fleet.json")
            if local_policy_path.is_file():
                try:
                    installed_policy = json.loads(
                        local_policy_path.read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    installed_policy = None

        zfs_diff, enroll_change = validate_candidate_policy(
            h,
            ctx.revision,
            states[h],
            candidate,
            installed_policy=installed_policy,
        )
        if enroll_change is not None:
            enrollment_changes.append(enroll_change)
            continue

        has_zfs_changes = bool(zfs_diff and zfs_diff.get("changes"))
        if ctx.verbose or has_zfs_changes:
            print(
                f"{h}: declared ZFS policy changes (live backup freshness unknown)",
                file=ctx.stderr,
                flush=True,
            )
            print(_compact_json(zfs_diff), file=ctx.stderr, flush=True)

    # Fail closed across ALL changed hosts before copying/digesting or applying.
    if enrollment_changes:
        raise EnrollmentMismatchError(enrollment_changes)

    if expected_closures is not None and ctx.publish_closures is not None:
        ctx.publish_closures()

    to_prepare = [h for h in changed if closures.get(h) is not None]

    def _digest_and_copy(h: str) -> str:
        path = closures[h]
        assert path is not None
        digest = ctx.digest_closure(path)
        if h != ctx.local_host:
            ctx.copy_closure(h, path, ctx.offline)
        return digest

    prepared_digests = run_parallel(to_prepare, _digest_and_copy)
    for h, digest in prepared_digests.items():
        digests[h] = digest


def operator_update(ctx: OperatorContext) -> int:
    """Execute the signed operator fleet update 2PC workflow."""
    if ctx.dry_run:
        return 0

    def _check_clean_head_reason() -> str | None:
        if ctx.checkout_diagnostic is not None:
            return ctx.checkout_diagnostic(ctx.repo_root, ctx.revision, ctx.offline)
        if ctx.clean_head is not None:
            return None if ctx.clean_head(ctx.repo_root, ctx.revision, ctx.offline) else "stale or dirty checkout"
        if check_clean_head(ctx.repo_root, ctx.revision, offline=ctx.offline):
            return None
        return diagnose_clean_head(ctx.repo_root, ctx.revision, offline=ctx.offline) or "stale or dirty checkout"

    def _checkout_error(message: str, reason: str, *, may_replan: bool = True) -> OperatorPlanError:
        error_type = (
            OriginAdvancedError
            if may_replan and not ctx.remote_signature and reason.startswith("origin/main advanced to ")
            else OperatorPlanError
        )
        return error_type(f"{message} ({reason})")

    # One outstanding challenge per host. Keep concurrent clients of this
    # checkout from replacing a plan while its operator reviews it.
    lock_fd = os.open(str(ctx.repo_root), os.O_RDONLY)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperatorPlanError(
                "ks: another signed session is using this checkout. Wait for it to finish."
            ) from exc

        clean_reason = _check_clean_head_reason()
        if clean_reason is not None:
            raise _checkout_error("ks: stale or dirty checkout", clean_reason)

        states: dict[str, dict[str, Any]] = {}
        closures: dict[str, str | None] = {}
        digests: dict[str, str | None] = {}
        changed: list[str] = []
        service_target: str | None = None
        services_spec: dict[str, Any] | None = None
        bundle: list[Any] | None = None
        protocol = PROTOCOL_OS
        prepare_op = "prepare"
        operations: tuple[str, ...] = ("verify", "apply")

        t_run_start = time.monotonic()
        timings: dict[str, float] = {}
        handoff = ctx.handoff or approval_handoff.HandoffController(
            stderr=ctx.stderr,
            on_milestone=ctx.on_milestone,
        )
        handoff.dispatch(
            approval_handoff.StartPreparing(
                fleet=ctx.fleet,
                hosts=tuple(ctx.hosts),
                deferred=False,
            )
        )

        # 1. Collect host status in parallel (reusing pre-fetched statuses when provided).
        t0 = time.monotonic()

        def _fetch_status(h: str) -> dict[str, Any]:
            if ctx.initial_statuses is not None and h in ctx.initial_statuses:
                return dict(ctx.initial_statuses[h])
            try:
                return ctx.operator_request(h, {"op": "status"})
            except Exception as exc:
                raise OperatorPlanError(
                    f"ks: {h} failed to return fleet status. No approval requested."
                ) from exc

        raw_statuses = run_parallel(ctx.hosts, _fetch_status)
        timings["status"] = time.monotonic() - t0
        for h in ctx.hosts:
            plan_view = ctx.targets[h]
            raw_status = raw_statuses[h]
            state = validate_host_status(h, plan_view.mode, ctx.fleet, raw_status)
            states[h] = state
            if ctx.verbose:
                summary = {
                    k: state.get(k)
                    for k in ("name", "mode", "current", "staged", "booted")
                    if k in state
                }
                print(_compact_json(summary), file=ctx.stdout, flush=True)

            if not ctx.check_auth and plan_view.svc_components:
                if h != ctx.service_host or plan_view.mode != "switch" or service_target is not None:
                    raise OperatorPlanError(
                        f"ks: signed services are only supported on the configured service host in switch mode (got {h}/{plan_view.mode})"
                    )
                service_target = h
                protocol = PROTOCOL_UPDATE
                tree = plan_view.svc_tree
                if not tree:
                    raise OperatorPlanError(f"ks: missing service tree hash for {h}")
                services_spec = {
                    "tree": tree,
                    "components": list(plan_view.svc_components),
                }
            elif ctx.check_auth or plan_view.os_needed:
                changed.append(h)

        if service_target is not None:
            # The service host goes last, after every other OS activation has succeeded.
            changed.append(service_target)
            for h in changed:
                st = states[h]
                if st.get("updates") != protocol or (
                    st.get("name") == service_target and st.get("services") is not True
                ):
                    raise OperatorPlanError(
                        f"{h}: signed service support needs operator installation. No changes applied."
                    )
            if ctx.package_services is None:
                raise OperatorPlanError("ks: signed services require a bundle provider")
            bundle = ctx.package_services(ctx.repo_root, ctx.revision)
            print(
                f"{service_target} privileged service reconciliation (includes executable admin scripts): {_compact_json(services_spec)}",
                file=ctx.stderr,
                flush=True,
            )

        # 2. Decide between approve-before-build (deferred) and legacy post-build flow.
        use_deferred = False
        up_to_date = "No signed work pending" if ctx.local_services_eligible else "Fleet up to date"
        if ctx.check_auth:
            prepare_op = "probe"
            protocol = PROTOCOL_CHECK
            operations = ("check",)
            for h in changed:
                current = states[h].get("current")
                if not isinstance(current, str) or not current:
                    raise OperatorPlanError(f"ks: {h} missing current system path")
                closures[h] = current
                digests[h] = "0" * 64
        else:
            if not changed:
                print(up_to_date, file=ctx.stdout, flush=True)
                if ctx.remote_signature:
                    os.write(ctx.remote_plan_fd, b"null\n")
                return 0

            os_hosts = [h for h in changed if ctx.targets[h].os_needed]
            if (
                not ctx.prepare_only
                and not ctx.offline
                and os_hosts
                and ctx.evaluate_closures is not None
                and all(_supports_deferred(states[h]) for h in changed)
            ):
                if ctx.remote_signature:
                    use_deferred = bool(ctx.remote_signer_supports_deferred)
                elif ctx.local_signer_supports_deferred is not None:
                    use_deferred = bool(ctx.local_signer_supports_deferred())
                elif ctx.local_host in states:
                    use_deferred = _supports_deferred(states[ctx.local_host])
                else:
                    try:
                        local_st = ctx.operator_request(ctx.local_host, {"op": "status"})
                        use_deferred = isinstance(local_st, Mapping) and _supports_deferred(
                            local_st
                        )
                    except Exception:
                        use_deferred = False

            expected_closures: dict[str, str] = {}
            if use_deferred:
                assert ctx.evaluate_closures is not None
                t_eval = time.monotonic()
                evaluated = ctx.evaluate_closures(os_hosts)
                timings["eval"] = time.monotonic() - t_eval
                for h in changed:
                    if ctx.targets[h].os_needed:
                        ev_path = evaluated.get(h)
                        if not isinstance(ev_path, str) or not ev_path:
                            raise OperatorPlanError(
                                f"ks: {h} failed to evaluate closure path before approval"
                            )
                        expected_closures[h] = ev_path
                        closures[h] = ev_path
                        digests[h] = None
                    else:
                        closures[h] = None
                        digests[h] = None
            else:
                t_build = time.monotonic()
                _build_and_verify_closures(
                    ctx, changed, service_target, states, closures, digests
                )
                timings["build+copy"] = time.monotonic() - t_build

            # Prune hosts whose resolved OS closure is already converged (no pending services)
            # so a second run on a converged fleet never re-prompts for operator approval.
            still_changed: list[str] = []
            for h in changed:
                t = ctx.targets[h]
                if t.os_needed and not t.svc_components:
                    target_closure = closures.get(h)
                    st = states[h]
                    if (
                        (t.mode == "boot" and st.get("staged") == target_closure)
                        or (
                            t.mode == "switch"
                            and st.get("current") == target_closure
                            and st.get("staged") == target_closure
                        )
                    ):
                        closures.pop(h, None)
                        digests.pop(h, None)
                        expected_closures.pop(h, None)
                        continue
                still_changed.append(h)
            changed = still_changed
            if not changed:
                print(up_to_date, file=ctx.stdout, flush=True)
                if ctx.remote_signature:
                    os.write(ctx.remote_plan_fd, b"null\n")
                return 0

        # Cache only Nix store contents. Never issue or save challenges, approvals
        # or success records here. The signing run must recompute its own plan.
        if ctx.prepare_only:
            clean_reason = _check_clean_head_reason()
            if clean_reason is not None:
                raise _checkout_error("ks: main changed during preparation", clean_reason)
            if ctx.publish_closures is not None:
                ctx.publish_closures()
            print(
                f"Prepared {ctx.revision}. No approval or activation. Run ks update to review.",
                file=ctx.stderr,
                flush=True,
            )
            return 0

        attestor_dir: Path | None = None
        attestor_key: Path | None = None
        attestor_pub: str | None = None
        verified_hosts: list[str] = []
        try:
            if use_deferred:
                gen_fn = ctx.generate_attestor or generate_attestor_keypair
                attestor_dir, attestor_key, attestor_pub = gen_fn()

            # 3. Select operator key and prepare challenges in parallel.
            fido_identity: str | None = None
            if not ctx.remote_signature:
                fido_identity = ctx.select_operator_key()

            t_prep = time.monotonic()

            def _fetch_prepare(h: str) -> dict[str, Any]:
                try:
                    return ctx.operator_request(h, {"op": prepare_op})
                except Exception as exc:
                    raise OperatorPlanError(
                        f"ks: {h} failed to issue a {prepare_op} challenge. No approval requested."
                    ) from exc

            prep_responses = run_parallel(changed, _fetch_prepare)
            timings["prepare"] = time.monotonic() - t_prep
            targets: list[dict[str, Any]] = []
            for h in changed:
                prep = prep_responses[h]
                if not isinstance(prep, Mapping) or "nonce" not in prep:
                    raise OperatorPlanError(f"ks: {h} returned invalid {prepare_op} response")
                without_nonce = {k: v for k, v in prep.items() if k != "nonce"}
                if without_nonce != states[h]:
                    raise OperatorPlanError(
                        f"ks: {h} state changed between status and {prepare_op}; aborting"
                    )
                target_obj: dict[str, Any] = {
                    "name": prep["name"],
                    "mode": prep["mode"],
                    "current": prep["current"],
                    "staged": prep["staged"],
                    "nonce": prep["nonce"],
                    "closure": closures[h],
                    "digest": digests[h],
                }
                if h == service_target:
                    target_obj["services"] = services_spec
                targets.append(target_obj)

            clean_reason = _check_clean_head_reason()
            if clean_reason is not None:
                raise _checkout_error("ks: stale or dirty checkout before signing", clean_reason)

            now = ctx.now_fn()
            ttl = DEFERRED_PLAN_TTL_SECONDS if use_deferred else PLAN_TTL_SECONDS
            plan: dict[str, Any] = {
                "protocol": protocol,
                "fleet": ctx.fleet,
                "revision": ctx.revision,
                "issued": now,
                "expires": now + ttl,
                "targets": targets,
            }
            if attestor_pub is not None:
                plan["attestor"] = attestor_pub

            timings["auth_handoff"] = time.monotonic() - t_run_start
            if ctx.on_approval_ready is not None:
                ctx.on_approval_ready()

            if ctx.check_auth:
                print(
                    "Authentication check only. This signature cannot activate any system.",
                    file=ctx.stderr,
                    flush=True,
                )

            # 4. Sign the plan via the Approval Handoff FSM (locally with retry, or remotely over fd 3/4).
            t_sign = time.monotonic()
            if ctx.remote_signature:
                handoff.dispatch(
                    approval_handoff.PlanReady(
                        key_label="remote-signer",
                        plan_summary=f"{ctx.fleet} @ {ctx.revision[:12]}",
                        hosts=tuple(changed),
                        max_attempts=1,
                    )
                )
                os.write(ctx.remote_plan_fd, (_compact_json(plan) + "\n").encode("utf-8"))
                sig = _read_remote_signature(ctx.remote_sig_fd)
                canonical_message = json.dumps(plan, indent=2) + "\n"
                envelope: dict[str, Any] = {"signature": sig, "message": canonical_message}
                handoff.dispatch(approval_handoff.SignerSucceeded())
            else:
                confirm_fn = ctx.confirm_retry or (
                    lambda msg: _default_confirm_retry(msg, ctx.stderr)
                )
                assert fido_identity is not None
                key_label = Path(fido_identity).name
                handoff.dispatch(
                    approval_handoff.PlanReady(
                        key_label=key_label,
                        plan_summary=f"{ctx.fleet} @ {ctx.revision[:12]}",
                        hosts=tuple(changed),
                        max_attempts=MAX_SIGN_ATTEMPTS,
                    )
                )
                envelope = None  # type: ignore[assignment]
                for attempt in range(1, MAX_SIGN_ATTEMPTS + 1):
                    assert fido_identity is not None
                    try:
                        envelope = ctx.sign_plan(fido_identity, plan)
                        handoff.dispatch(approval_handoff.SignerSucceeded())
                        break
                    except KeyboardInterrupt:
                        if handoff.state not in approval_handoff.TERMINAL_STATES:
                            handoff.dispatch(approval_handoff.Cancelled("interrupted by operator"))
                        raise
                    except OperatorPlanError as exc:
                        can_retry = attempt < MAX_SIGN_ATTEMPTS
                        if handoff.state not in approval_handoff.TERMINAL_STATES:
                            handoff.dispatch(
                                approval_handoff.SignerFailed(
                                    reason=str(exc),
                                    can_retry=can_retry,
                                )
                            )
                        if not can_retry or not confirm_fn(
                            f"ks: YubiKey signing failed ({exc}). Retry ({attempt}/{MAX_SIGN_ATTEMPTS - 1})?"
                        ):
                            if handoff.state == approval_handoff.HandoffState.RETRY_PROMPT:
                                handoff.dispatch(approval_handoff.RetryDeclined())
                            raise
                        try:
                            fido_identity = ctx.select_operator_key()
                        except Exception:
                            pass
                        if handoff.state == approval_handoff.HandoffState.RETRY_PROMPT:
                            handoff.dispatch(
                                approval_handoff.RetryAccepted(
                                    key_label=Path(fido_identity).name,
                                )
                            )
                assert envelope is not None
            timings["sign"] = time.monotonic() - t_sign
            if ctx.on_approval_accepted is not None:
                ctx.on_approval_accepted()

            attestations: dict[str, str] = {}

            # 5. Execute 2PC operations (check, or verify [-> deferred build] -> apply).
            for op in operations:
                if op == "apply" and use_deferred:
                    t_build = time.monotonic()
                    try:
                        # Clear evaluated paths before realizing; verify built paths match approved paths.
                        for h in changed:
                            if ctx.targets[h].os_needed:
                                closures[h] = None
                        _build_and_verify_closures(
                            ctx, changed, service_target, states, closures, digests,
                            expected_closures=expected_closures,
                        )
                        plan_hash = hashlib.sha256(
                            envelope["message"].encode("utf-8")
                        ).hexdigest()
                        attest_fn = ctx.sign_attestation or sign_build_attestation
                        assert attestor_key is not None
                        for h in changed:
                            if not ctx.targets[h].os_needed:
                                continue
                            path = closures[h]
                            dig = digests[h]
                            assert path is not None and dig is not None
                            attestations[h] = attest_fn(attestor_key, plan_hash, h, path, dig)
                    except (Exception, SystemExit):
                        _cancel_hosts(ctx, verified_hosts)
                        raise
                    timings["build+copy"] = time.monotonic() - t_build
                    os_count = sum(1 for h in changed if ctx.targets[h].os_needed)
                    print(
                        f"ks: built and attested {os_count} closure(s) in {timings['build+copy']:.1f}s. "
                        f"Applying approved revision {ctx.revision[:12]}...",
                        file=ctx.stderr,
                        flush=True,
                    )

                clean_reason = _check_clean_head_reason()
                if clean_reason is not None:
                    # In deferred approve-before-build mode, the signed plan, host verification,
                    # and immutable pinned .drv build+attestation are already cryptographically
                    # bound to ctx.revision. If the local checkout is still clean at ctx.revision
                    # and *only* remote origin/main advanced during the build, warn and apply the
                    # already-approved revision. All other failures (dirty tree, branch/HEAD
                    # mismatch, failed origin query, or custom clean_head rejection) still fail closed.
                    remote_only_advance = (
                        op == "apply"
                        and use_deferred
                        and clean_reason.startswith("origin/main advanced to ")
                    )
                    if remote_only_advance:
                        print(
                            f"ks: note — {clean_reason}; "
                            f"applying your already-approved revision {ctx.revision[:12]}.",
                            file=ctx.stderr,
                            flush=True,
                        )
                    else:
                        if verified_hosts:
                            _cancel_hosts(ctx, verified_hosts)
                        raise _checkout_error(
                            f"ks: stale or dirty checkout before {op}",
                            clean_reason,
                            may_replan=op != "apply",
                        )

                t_op = time.monotonic()

                def _exec_op(h: str, _op: str = op) -> dict[str, Any]:
                    print(f"{h}: {_op} signed plan", file=ctx.stderr, flush=True)
                    req = dict(envelope)
                    req["op"] = _op
                    if h == service_target:
                        req["bundle"] = bundle
                    if _op == "apply" and use_deferred and ctx.targets[h].os_needed:
                        req["attestation"] = attestations[h]
                    try:
                        return ctx.operator_request(h, req)
                    except Exception as exc:
                        raise HostApplyError(
                            h,
                            _op,
                            f"{h}: {_op} failed. Stop and inspect generations before retrying.",
                        ) from exc

                def _process_op_batch(batch: Sequence[str], _op: str = op) -> None:
                    try:
                        batch_results = run_parallel(batch, _exec_op)
                    except HostApplyError:
                        if _op == "verify" and use_deferred and verified_hosts:
                            _cancel_hosts(ctx, verified_hosts)
                        raise
                    for h in batch:
                        result = batch_results[h]
                        if _op == "check":
                            if result.get("authenticated") != h:
                                raise OperatorPlanError(
                                    f"{h}: check response did not authenticate {h}"
                                )
                            print(f"{h}: hardware signature verified", file=ctx.stdout, flush=True)
                        elif _op == "verify":
                            if result.get("verified") != h:
                                if use_deferred and verified_hosts:
                                    _cancel_hosts(ctx, verified_hosts)
                                raise HostApplyError(
                                    h, _op, f"{h}: verify response did not verify {h}"
                                )
                            verified_hosts.append(h)
                        else:
                            plan_view = ctx.targets[h]
                            expected_path = (
                                closures[h] if plan_view.os_needed else states[h].get("current")
                            )
                            if (
                                result.get("applied") != h
                                or result.get("mode") != plan_view.mode
                                or result.get("staged") != expected_path
                                or (
                                    plan_view.mode != "boot"
                                    and result.get("current") != expected_path
                                )
                            ):
                                raise HostApplyError(
                                    h, _op, f"{h}: unexpected apply receipt: {result}"
                                )
                            if ctx.verbose:
                                print(_compact_json(result), file=ctx.stdout, flush=True)

                            if h == service_target:
                                if result.get("services") != services_spec:
                                    raise HostApplyError(
                                        h,
                                        _op,
                                        f"{h}: apply receipt missing expected services confirmation",
                                    )
                            if ctx.on_applied is not None:
                                ctx.on_applied(h, plan_view, closures[h])

                if op in ("verify", "check") and handoff.state == approval_handoff.HandoffState.SIGNED:
                    handoff.dispatch(approval_handoff.VerifyStarted())

                if op == "apply":
                    # Apply sequentially so a failure on one host halts before mutating later hosts
                    # and every succeeded host records its receipt immediately.
                    for h in changed:
                        _process_op_batch([h])
                else:
                    try:
                        _process_op_batch(changed)
                    except Exception as exc:
                        if op in ("verify", "check") and handoff.state == approval_handoff.HandoffState.VERIFYING:
                            handoff.dispatch(approval_handoff.VerifyFailed(str(exc)))
                        raise
                    if op in ("verify", "check") and handoff.state == approval_handoff.HandoffState.VERIFYING:
                        handoff.dispatch(approval_handoff.VerifySucceeded(tuple(changed)))
                        if op == "verify" and ctx.on_approval_verified is not None:
                            ctx.on_approval_verified()
                timings[op] = time.monotonic() - t_op

            if not ctx.check_auth and ctx.publish_closures is not None:
                ctx.publish_closures()

            total_s = time.monotonic() - t_run_start
            print(_format_timings(timings, total_s), file=ctx.stderr, flush=True)
            return 0
        finally:
            total_s = time.monotonic() - t_run_start
            if ctx.phase_timings is not None:
                ctx.phase_timings.update(timings)
                ctx.phase_timings["total"] = total_s
            if attestor_dir is not None:
                shutil.rmtree(attestor_dir, ignore_errors=True)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
