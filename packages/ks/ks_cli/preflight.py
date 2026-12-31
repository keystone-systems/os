"""Read-only preflight checks for `ks update --dry-run` to catch failures ahead of time.

Every check here is strictly non-mutating:
- Never pulls git, never writes lock files, never runs `nix build`, never calls
  `prepare` / `verify` / `apply`, and never prompts for YubiKey PIN/touch or sudo.
- Surfaces actionable, machine-readable `Diagnostic` records (`code`, `severity`,
  `host`, `message`, `remediation`) so agents and operators catch failures before
  entering the live update or approval handoff loop.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ks_cli import flow_metrics, operator_plan, signed_cache


def check_checkout_hygiene(
    repo_root: Path,
    *,
    offline: bool,
    tracker: flow_metrics.FlowTracker,
) -> str:
    """Verify branch, clean working tree, and origin/main alignment (read-only)."""
    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            return subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                ["git", *args], 124, "", "git command timed out after 15s"
            )

    head_res = _git("rev-parse", "HEAD")
    if head_res.returncode != 0 or not head_res.stdout.strip():
        tracker.add_diagnostic(
            "NOT_A_GIT_REPO",
            "error",
            f"checkout at {repo_root} is not a valid git repository",
            remediation="Point --flake at a clean git checkout on main.",
        )
        return ""
    rev = head_res.stdout.strip()

    branch_res = _git("branch", "--show-current")
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""
    if branch != "main":
        tracker.add_diagnostic(
            "WRONG_BRANCH",
            "error",
            f"checkout is on branch '{branch or 'detached'}'; signed updates require 'main'",
            remediation="Switch to a clean main checkout or pass --dev for local testing.",
        )

    dirty_res = _git("status", "--porcelain")
    if dirty_res.returncode != 0:
        tracker.add_diagnostic(
            "GIT_STATUS_FAILED",
            "error",
            f"git status failed in {repo_root}: {dirty_res.stderr.strip() or 'non-zero exit'}",
            remediation="Inspect git repository health before running ks update.",
        )
    elif dirty_res.stdout.strip():
        dirty_count = len(dirty_res.stdout.strip().splitlines())
        tracker.add_diagnostic(
            "DIRTY_CHECKOUT",
            "error",
            f"checkout has {dirty_count} uncommitted change(s); signed updates require a clean tree",
            remediation="Commit/stash changes on main or pass --dev.",
        )

    origin_res = _git("rev-parse", "origin/main")
    if origin_res.returncode != 0 or origin_res.stdout.strip() != rev:
        tracker.add_diagnostic(
            "HEAD_NOT_ORIGIN_MAIN",
            "warning" if offline else "error",
            "local HEAD does not match origin/main",
            remediation="Run 'git pull --ff-only origin main' or push your main commits before ks update.",
        )

    if not offline:
        ls_res = _git("ls-remote", "--exit-code", "origin", "refs/heads/main")
        if ls_res.returncode != 0:
            tracker.add_diagnostic(
                "ORIGIN_UNREACHABLE",
                "error",
                "could not verify remote origin/main via git ls-remote (live signed updates fail closed)",
                remediation="Check network/SSH access to origin or use --offline.",
            )
        elif ls_res.stdout.strip() != f"{rev}\trefs/heads/main":
            tracker.add_diagnostic(
                "ORIGIN_MAIN_ADVANCED",
                "warning",
                "remote origin/main differs from local HEAD; live 'ks update' will fast-forward before signing",
                remediation="Run 'git pull --ff-only origin main' to preview the latest origin/main.",
            )

    return rev


def check_checkout_lock(repo_root: Path, tracker: flow_metrics.FlowTracker) -> None:
    """Probe whether another signed `ks update` currently holds the checkout flock."""
    try:
        fd = os.open(str(repo_root), os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            tracker.add_diagnostic(
                "CHECKOUT_LOCKED",
                "error",
                f"another signed ks update session currently holds the lock on {repo_root}",
                remediation="Wait for the active ks update to finish before starting another.",
            )
    finally:
        os.close(fd)


def check_operator_key(
    *,
    remote_signature: bool,
    select_key: Callable[[], str],
    tracker: flow_metrics.FlowTracker,
) -> str | None:
    """Advisory read-only check for a connected Keystone FIDO2 SSH key."""
    if remote_signature:
        return None
    try:
        key_path = select_key()
        tracker.add_diagnostic(
            "OPERATOR_KEY_READY",
            "info",
            f"connected operator key ready: {Path(key_path).name}",
        )
        return key_path
    except Exception as exc:
        msg = str(exc)
        code = "MULTIPLE_OPERATOR_KEYS" if "multiple" in msg.lower() else "NO_OPERATOR_KEY"
        tracker.add_diagnostic(
            code,
            "warning",
            msg,
            remediation="Plug in a single registered YubiKey before running live 'ks update', or use --sudo.",
        )
        return None


def run_signed_dry_run_preflight(
    *,
    repo_root: Path,
    fleet: str,
    revision: str,
    hosts: Sequence[str],
    modes: Mapping[str, str],
    plans: Mapping[str, Any],
    operator_client: str,
    offline: bool,
    remote_signature: bool,
    local_build: bool,
    service_host: str | None,
    operator_request: Callable[[str, Mapping[str, Any]], dict[str, Any]],
    select_operator_key: Callable[[], str] = operator_plan.select_connected_operator_key,
    probe_signed_cache: Callable[[str], str | None] | None = None,
    tracker: flow_metrics.FlowTracker,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Run all read-only preflight checks for a signed `ks update --dry-run`.

    Returns `(host_details, deferred_eligible)`.
    """
    host_details: dict[str, dict[str, Any]] = {
        h: {
            "mode": modes[h],
            "osNeeded": bool(plans[h].os_needed),
            "osReason": str(plans[h].os_reason),
            "svcComponents": list(plans[h].svc_components),
            "reachable": None,
            "deferred": None,
            "cacheStatus": "skipped",
        }
        for h in hosts
    }

    # 1. Checkout hygiene & lock contention
    resolved_rev = check_checkout_hygiene(repo_root, offline=offline, tracker=tracker) or revision
    check_checkout_lock(repo_root, tracker)

    # 2. Operator client binary check
    client_ok = os.path.isfile(operator_client) and os.access(operator_client, os.X_OK)
    if not client_ok:
        tracker.add_diagnostic(
            "OPERATOR_CLIENT_MISSING",
            "error",
            f"operator client not found or not executable: {operator_client}",
            remediation="Ensure keystone.security.operatorFleet.enable = true on this host or pass --sudo.",
        )

    # 3. Operator key readiness (advisory warning — agent may be running before human plugs in key)
    check_operator_key(
        remote_signature=remote_signature,
        select_key=select_operator_key,
        tracker=tracker,
    )

    # 4. Parallel read-only host `status` probes (NEVER calls `prepare`!)
    statuses: dict[str, dict[str, Any]] = {}
    if client_ok and hosts:
        def _probe_status(h: str) -> tuple[dict[str, Any] | None, str | None]:
            try:
                return operator_request(h, {"op": "status"}), None
            except Exception as exc:
                return None, str(exc)

        raw_results = operator_plan.run_parallel(hosts, _probe_status)
        for h in hosts:
            raw, err = raw_results[h]
            if err is not None or raw is None:
                host_details[h]["reachable"] = False
                tracker.add_diagnostic(
                    "HOST_UNREACHABLE",
                    "error",
                    f"failed to query ks-operator-fleet status: {err}",
                    host=h,
                    remediation=f"Check SSH connectivity and ks-operator-fleet.socket on {h}.",
                )
                continue
            host_details[h]["reachable"] = True
            try:
                st = operator_plan.validate_host_status(h, modes[h], fleet, raw)
            except operator_plan.OperatorPlanError as exc:
                # Provide specific diagnostic if it's a pending generation mismatch.
                if (
                    isinstance(raw, Mapping)
                    and modes[h] != "boot"
                    and raw.get("current") != raw.get("staged")
                ):
                    tracker.add_diagnostic(
                        "PENDING_GENERATION",
                        "error",
                        f"staged generation differs from running generation on switch host {h}",
                        host=h,
                        remediation=f"Reboot {h} or reconcile the staged generation before running signed switch.",
                    )
                else:
                    tracker.add_diagnostic(
                        "HOST_STATUS_INVALID",
                        "error",
                        str(exc),
                        host=h,
                        remediation=f"Inspect /etc/keystone/operator-fleet.json on {h}.",
                    )
                continue

            statuses[h] = st
            host_details[h]["current"] = st.get("current")
            host_details[h]["staged"] = st.get("staged")
            host_details[h]["deferred"] = bool(st.get("deferred") is True)

            if plans[h].svc_components:
                if (
                    h != service_host
                    or modes[h] != "switch"
                    or st.get("updates") != operator_plan.PROTOCOL_UPDATE
                    or st.get("services") is not True
                ):
                    tracker.add_diagnostic(
                        "SERVICES_UNSUPPORTED",
                        "error",
                        f"{h} does not advertise signed service support ({operator_plan.PROTOCOL_UPDATE})",
                        host=h,
                        remediation=f"Run 'ks update --sudo --os-only {h}' to update operator-fleet enrollment.",
                    )

    os_hosts = [h for h in hosts if plans[h].os_needed]
    deferred_eligible = (
        not offline
        and bool(os_hosts)
        and len(statuses) == len(hosts)
        and bool(statuses)
        and all(statuses[h].get("deferred") is True for h in hosts)
    )
    if statuses and not offline and os_hosts and not deferred_eligible:
        non_deferred = [h for h in hosts if h in statuses and statuses[h].get("deferred") is not True]
        if non_deferred:
            tracker.add_diagnostic(
                "DEFERRED_DISABLED",
                "info",
                f"approve-before-build disabled on {', '.join(non_deferred)}; update will build before YubiKey prompt",
                remediation="Enable keystone.security.operatorFleet.allowDeferredBuild = true for faster auth handoff.",
            )

    # 5. Parallel read-only signed OS cache verification + enrollment drift check
    if probe_signed_cache is not None and not offline and not local_build:
        def _probe_cache(h: str) -> tuple[str | None, str | None]:
            try:
                return probe_signed_cache(h), None
            except signed_cache.SignedCacheVerificationError as exc:
                return None, str(exc)
            except Exception as exc:
                return None, str(exc)

        cache_results = operator_plan.run_parallel(os_hosts, _probe_cache)
        for h in os_hosts:
            store_path, err = cache_results[h]
            if err is not None:
                host_details[h]["cacheStatus"] = "error"
                tracker.add_diagnostic(
                    "CACHE_VERIFY_FAILED",
                    "error",
                    f"signed OS cache verification failed (fail closed): {err}",
                    host=h,
                    remediation="Re-publish the signed OS channel manifest or pass --local-build.",
                )
            elif store_path is not None:
                host_details[h]["cacheStatus"] = "hit"
                host_details[h]["cachedClosure"] = store_path
                tracker.add_diagnostic(
                    "CACHE_HIT",
                    "info",
                    f"signed OS cache verified for {h}@{resolved_rev[:8]} (zero-eval)",
                    host=h,
                )
                # If the cached closure is already materialized locally, check enrollment drift!
                policy_file = Path(store_path) / "etc/keystone/operator-fleet.json"
                if h in statuses and policy_file.is_file():
                    try:
                        candidate = json.loads(policy_file.read_text(encoding="utf-8"))
                        _zfs, enroll_change = operator_plan.validate_candidate_policy(
                            h, resolved_rev, statuses[h], candidate
                        )
                        if enroll_change is not None:
                            tracker.add_diagnostic(
                                "ENROLLMENT_MISMATCH",
                                "error",
                                f"fleet enrollment changed on {h} ({enroll_change.reason})",
                                host=h,
                                remediation=f"Run 'ks update --sudo --os-only {h}' before signed fleet update.",
                            )
                    except (OSError, ValueError, operator_plan.OperatorPlanError) as exc:
                        tracker.add_diagnostic(
                            "CANDIDATE_POLICY_INVALID",
                            "error",
                            f"candidate operator-fleet.json invalid on {h}: {exc}",
                            host=h,
                            remediation=f"Rebuild or re-publish {h} for revision {resolved_rev[:8]}.",
                        )
            else:
                host_details[h]["cacheStatus"] = "miss"
                tracker.add_diagnostic(
                    "CACHE_MISS",
                    "info",
                    f"no signed OS cache entry for {h}@{resolved_rev[:8]}; will evaluate/build locally",
                    host=h,
                )

    return host_details, deferred_eligible
