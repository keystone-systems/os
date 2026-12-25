"""Host-agnostic signed operator fleet 2PC planner for `ks update`.

Stdlib-only Python (zero jq dependency). Enforces all host-side security
invariants:
- Non-blocking checkout lock (flock) so concurrent sessions cannot collide.
- Clean main HEAD check before status, prepare, sign, verify, and apply.
- Fail-closed enrollment verification across every changed OS host before any
  challenge or YubiKey signature is requested, with actionable in-place
  migration guidance (`ks update --sudo --os-only <hosts>`).
- Deferred YubiKey selection: key lookup and PIN/touch prompts run only after
  builds, closure copies, and enrollment verification succeed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

PROTOCOL_OS = "keystone-operator-os-v1"
PROTOCOL_UPDATE = "keystone-operator-update-v2"
PROTOCOL_CHECK = "keystone-operator-check-v1"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
IDENTITY_PATH_RE = re.compile(r"^[a-zA-Z0-9_./-]+$")
PLAN_TTL_SECONDS = 600
MAX_SIGNATURE_BYTES = 8192
REMOTE_SIG_TIMEOUT_SECONDS = 600


class OperatorPlanError(RuntimeError):
    """Fail-closed error raised during signed operator fleet orchestration."""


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


def check_clean_head(repo_root: Path, revision: str, *, offline: bool) -> bool:
    """Verify repo_root is a clean main checkout matching revision and origin/main."""

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    branch = _git("branch", "--show-current")
    if branch.returncode != 0 or branch.stdout.strip() != "main":
        return False
    head = _git("rev-parse", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != revision:
        return False
    origin_main = _git("rev-parse", "origin/main")
    if origin_main.returncode != 0 or origin_main.stdout.strip() != revision:
        return False
    dirty = _git("status", "--porcelain")
    if dirty.returncode != 0 or dirty.stdout.strip() != "":
        return False
    if offline:
        return True
    ls_remote = _git("ls-remote", "--exit-code", "origin", "refs/heads/main")
    return ls_remote.returncode == 0 and ls_remote.stdout.strip() == f"{revision}\trefs/heads/main"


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


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


def operator_update(ctx: OperatorContext) -> int:
    """Execute the signed operator fleet update 2PC workflow."""
    if ctx.dry_run:
        return 0

    clean_head_fn = ctx.clean_head or (
        lambda repo, rev, off: check_clean_head(repo, rev, offline=off)
    )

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

        if not clean_head_fn(ctx.repo_root, ctx.revision, ctx.offline):
            raise OperatorPlanError("ks: stale or dirty checkout")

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

        # 1. Collect host status (no key selection or YubiKey prompt yet).
        for h in ctx.hosts:
            plan_view = ctx.targets[h]
            try:
                raw_status = ctx.operator_request(h, {"op": "status"})
            except Exception as exc:
                raise OperatorPlanError(
                    f"ks: {h} failed to return fleet status. No approval requested."
                ) from exc
            state = validate_host_status(h, plan_view.mode, ctx.fleet, raw_status)
            states[h] = state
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

        # 2. Build closures, verify candidate policies & enrollment, and copy to remote hosts.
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
                print("Fleet up to date", file=ctx.stdout, flush=True)
                if ctx.remote_signature:
                    os.write(ctx.remote_plan_fd, b"null\n")
                return 0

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

                print(
                    f"{h}: declared ZFS policy changes (live backup freshness unknown)",
                    file=ctx.stderr,
                    flush=True,
                )
                print(_compact_json(zfs_diff), file=ctx.stderr, flush=True)

            # Fail closed across ALL changed hosts before copying/digesting or prompting YubiKey.
            if enrollment_changes:
                raise EnrollmentMismatchError(enrollment_changes)

            for h in changed:
                path = closures.get(h)
                if path is None:
                    continue
                digests[h] = ctx.digest_closure(path)
                if h != ctx.local_host:
                    ctx.copy_closure(h, path, ctx.offline)

        # Cache only Nix store contents. Never issue or save challenges, approvals
        # or success records here. The signing run must recompute its own plan.
        if ctx.prepare_only:
            if not clean_head_fn(ctx.repo_root, ctx.revision, ctx.offline):
                raise OperatorPlanError("ks: main changed during preparation")
            print(
                f"Prepared {ctx.revision}. No approval or activation. Run ks update to review.",
                file=ctx.stderr,
                flush=True,
            )
            return 0

        # 3. Deferred key selection: only now that builds, copies, and enrollment
        #    checks succeeded do we select the YubiKey and prepare challenges.
        fido_identity: str | None = None
        if not ctx.remote_signature:
            fido_identity = ctx.select_operator_key()

        targets: list[dict[str, Any]] = []
        for h in changed:
            try:
                prep = ctx.operator_request(h, {"op": prepare_op})
            except Exception as exc:
                raise OperatorPlanError(
                    f"ks: {h} failed to issue a {prepare_op} challenge. No approval requested."
                ) from exc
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

        if not clean_head_fn(ctx.repo_root, ctx.revision, ctx.offline):
            raise OperatorPlanError("ks: stale or dirty checkout before signing")

        now = ctx.now_fn()
        if ctx.check_auth:
            print(
                "Authentication check only. This signature cannot activate any system.",
                file=ctx.stderr,
                flush=True,
            )
        else:
            if hasattr(ctx.stderr, "isatty") and ctx.stderr.isatty():
                ctx.stderr.write("\a")
            print("Ready for YubiKey approval.", file=ctx.stderr, flush=True)
            print(
                "Review storage, backup coverage and rollback before signing. Unverified effects require manual review.",
                file=ctx.stderr,
                flush=True,
            )

        plan: dict[str, Any] = {
            "protocol": protocol,
            "fleet": ctx.fleet,
            "revision": ctx.revision,
            "issued": now,
            "expires": now + PLAN_TTL_SECONDS,
            "targets": targets,
        }

        # 4. Sign the plan (locally via operator_client or remotely over fd 3/4).
        if ctx.remote_signature:
            os.write(ctx.remote_plan_fd, (_compact_json(plan) + "\n").encode("utf-8"))
            sig = _read_remote_signature(ctx.remote_sig_fd)
            canonical_message = json.dumps(plan, indent=2) + "\n"
            envelope: dict[str, Any] = {"signature": sig, "message": canonical_message}
        else:
            assert fido_identity is not None
            key_label = Path(fido_identity).name
            print(
                f"ks: using connected key {key_label}. Follow PIN and touch prompts.",
                file=ctx.stderr,
                flush=True,
            )
            envelope = ctx.sign_plan(fido_identity, plan)

        # 5. Execute 2PC operations (check, or verify -> apply).
        for op in operations:
            if not clean_head_fn(ctx.repo_root, ctx.revision, ctx.offline):
                raise OperatorPlanError(f"ks: stale or dirty checkout before {op}")
            for h in changed:
                print(f"{h}: {op} signed plan", file=ctx.stderr, flush=True)
                req = dict(envelope)
                req["op"] = op
                if h == service_target:
                    req["bundle"] = bundle
                try:
                    result = ctx.operator_request(h, req)
                except Exception as exc:
                    raise OperatorPlanError(
                        f"{h}: {op} failed. Stop and inspect generations before retrying."
                    ) from exc

                if op == "check":
                    if result.get("authenticated") != h:
                        raise OperatorPlanError(f"{h}: check response did not authenticate {h}")
                    print(f"{h}: hardware signature verified", file=ctx.stdout, flush=True)
                elif op == "verify":
                    if result.get("verified") != h:
                        raise OperatorPlanError(f"{h}: verify response did not verify {h}")
                else:
                    plan_view = ctx.targets[h]
                    expected_path = (
                        closures[h] if plan_view.os_needed else states[h].get("current")
                    )
                    if (
                        result.get("applied") != h
                        or result.get("mode") != plan_view.mode
                        or result.get("staged") != expected_path
                        or (plan_view.mode != "boot" and result.get("current") != expected_path)
                    ):
                        raise OperatorPlanError(f"{h}: unexpected apply receipt: {result}")
                    print(_compact_json(result), file=ctx.stdout, flush=True)

                    if h == service_target:
                        if result.get("services") != services_spec:
                            raise OperatorPlanError(
                                f"{h}: apply receipt missing expected services confirmation"
                            )
                    if ctx.on_applied is not None:
                        ctx.on_applied(h, plan_view, closures[h])

        return 0
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
